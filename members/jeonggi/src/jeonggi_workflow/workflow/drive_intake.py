"""승인된 원본 한 건을 복사하고 인증된 Drive 알림으로 변경을 확인한다."""

import logging
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import replace
from hashlib import sha256
from hmac import compare_digest
from http import HTTPStatus
from secrets import token_urlsafe
from threading import Lock
from time import time
from urllib.parse import urlsplit
from uuid import uuid4

from ..config import DRIVE_NOTIFICATION_PATH
from ..integrations.drive import RUN_PROPERTY, DriveAPI, DriveRequestError
from ..integrations.slack import SlackAudioSource, SlackFile, SlackRequestError
from ..storage.drive_intake import CopyJob, DriveStore, Watch, drive_policy
from ..storage.slack_intake import IntakeRun

_LOG = logging.getLogger(__name__)
_MAX_PAGES = 10
_WATCH_SECONDS = 3600
DRIVE_HEADERS = ("X-Goog-Channel-Id", "X-Goog-Channel-Token", "X-Goog-Resource-Id", "X-Goog-Resource-State")


def matches_original(item: dict[str, object] | None, job: CopyJob) -> bool:
    properties = item.get("appProperties") if item else None
    return bool(
        item and item.get("id") == job.drive_file_id and item.get("parents") == [job.folder_id]
        and item.get("mimeType") == job.mime_type and item.get("size") == str(job.size)
        and item.get("trashed") is False and item.get("shared") is False and item.get("ownedByMe") is True
        and isinstance(properties, dict) and properties.get(RUN_PROPERTY) == job.run_id
    )


def original_version(item: dict[str, object] | None) -> str | None:
    # https://developers.google.com/workspace/drive/api/reference/rest/v3/files#File
    version = item.get("version") if item else None
    return version if isinstance(version, str) and re.fullmatch(r"[1-9][0-9]{0,18}", version) else None


class DriveIntake:
    def __init__(
        self, store: DriveStore, slack: SlackAudioSource, api: DriveAPI, folder_id: str, *, transcribe: bool = False,
        speaker_review: bool = False,
    ) -> None:
        self.store = store
        self.folder_id = folder_id
        self.transcribe = transcribe
        self.speaker_review = speaker_review
        self._slack = slack
        self._api = api
        self._copy_lock = Lock()

    @property
    def policy(self) -> str:
        return drive_policy(self.folder_id, transcribe=self.transcribe, speaker_review=self.speaker_review)

    def ready(self) -> bool:
        watch = self.store.watch_for(self.folder_id)
        return bool(watch and watch.active)

    def approve(self, run: IntakeRun, audio: SlackFile, meeting_date: str | None, *, dm_review_app: str | None = None) -> bool:
        return self.store.approve_copy(run, folder_id=self.folder_id, file_id=audio.file_id,
                                       meeting_date=meeting_date, mime_type=audio.mime_type, size=audio.size,
                                       transcribe=self.transcribe, speaker_review=self.speaker_review,
                                       dm_review_app=dm_review_app)

    def copy(self, run_id: str) -> None:
        # ACK 뒤에만 실행한다. DB 선점은 중복 제출에서 같은 작업을 한 번만 허용한다.
        try:
            with self._copy_lock:
                job = self.store.claim_copy(run_id, self.folder_id)
                if job:
                    self._copy_claimed(job)
        except sqlite3.Error:
            _LOG.warning("Drive 복사 상태를 SQLite에서 확인하지 못했습니다.")

    def _copy_claimed(self, job: CopyJob) -> None:
        stored = False
        try:
            self._api.require_sandbox_folder(job.folder_id)
            source = self._slack.file_info(job.slack_file_id)
            if (not source.hosted or (source.file_id, source.user_id, source.mime_type, source.size)
                    != (job.slack_file_id, job.user_id, job.mime_type, job.size)):
                raise SlackRequestError("Slack 파일 정보가 접수 승인 때와 다릅니다.")
            audio = self._slack.download_audio(source)
            if len(audio) != job.size:
                raise SlackRequestError("Slack 원본 길이가 접수 승인 때와 다릅니다.")
            file_id = self._api.generate_file_id()
            if not self.store.set_file_id(job.run_id, file_id, source_sha256=sha256(audio).hexdigest()):
                raise DriveRequestError("업로드 전에 대상 Drive ID를 확보하지 못했습니다.")
            job = replace(job, drive_file_id=file_id)
            try:
                self._api.upload_original(file_id, job.folder_id, job.run_id, job.mime_type, audio)
            except DriveRequestError:
                # 타임아웃·충돌은 쓰기 미실행의 증거가 아니다. 예약한 ID만 재조회한다.
                self.store.note_recheck(job.run_id)
            stored = matches_original(self._api.get_file(file_id), job)
        except (DriveRequestError, SlackRequestError):
            _LOG.warning("승인된 원본의 복사 결과를 자동 확인하지 못했습니다.")
        finally:
            self.store.finish_copy(job.run_id, stored=stored)


class DriveFeed:
    def __init__(self, store: DriveStore, api: DriveAPI, folder_id: str) -> None:
        self._store = store
        self._api = api
        self._folder_id = folder_id
        self._feed_lock = Lock()

    def register_watch(self, address: str) -> Watch:
        url = urlsplit(address)
        if (url.scheme != "https" or not url.hostname or url.netloc != url.hostname
                or url.path != DRIVE_NOTIFICATION_PATH or url.query or url.fragment):
            raise ValueError("수신 주소는 공개 HTTPS의 /drive/notifications 경로여야 합니다.")
        existing = self._store.watch_for(self._folder_id)
        if existing and existing.expires_at > time():
            raise DriveRequestError("기존 Drive 구독이 유효하거나 등록 결과를 확인 중입니다.")
        self._api.require_sandbox_folder(self._folder_id)
        cursor = existing.cursor if existing else self._api.start_cursor()
        channel_id, token = uuid4().hex, token_urlsafe(32)
        expires_ms = int((time() + _WATCH_SECONDS) * 1000)
        # sync가 watch 응답보다 먼저 올 수 있어 채널/검증값을 먼저 저장한다.
        watch = self._store.reserve_watch(Watch(self._folder_id, cursor, channel_id,
                                                sha256(token.encode()).hexdigest(), None, expires_ms / 1000))
        if not watch:
            raise DriveRequestError("기존 Drive 구독이 유효합니다.")
        resource, returned_expiry = self._api.watch(watch.cursor, channel_id, token, address, expires_ms)
        if not self._store.confirm_watch(channel_id, resource, returned_expiry / 1000):
            raise DriveRequestError("Drive 구독 결과를 기록하지 못했습니다.")
        saved = self._store.watch_for(self._folder_id)
        if saved is None or (saved.channel_id, saved.resource_id) != (channel_id, resource):
            raise DriveRequestError("Drive 구독 재조회 결과가 일치하지 않습니다.")
        return saved

    def stop_watch(self, *, expected: Watch | None = None) -> None:
        watch = self._store.watch_for(self._folder_id)
        if not watch or not watch.channel_id or not watch.resource_id:
            raise DriveRequestError("중지할 Drive 구독이 확인되지 않습니다.")
        if expected is not None and (watch.channel_id, watch.resource_id) != (expected.channel_id, expected.resource_id):
            raise DriveRequestError("이 창에서 등록한 Drive 구독과 달라 중지하지 않았습니다.")
        self._api.stop_watch(watch.channel_id, watch.resource_id)
        self._store.close_watch(watch.channel_id)

    def notify(self, headers: Mapping[str, str]) -> HTTPStatus:
        # 헤더만 알림으로 사용한다. 파일 상세는 인증된 API의 변경 목록에서 읽는다.
        normalized = {key.lower(): value for key, value in headers.items()}
        channel_id, token, resource, state = (normalized.get(key.lower(), "") for key in DRIVE_HEADERS)
        if not (channel_id and resource and token and token.isascii() and len(token) <= 256):
            return HTTPStatus.UNAUTHORIZED
        try:
            with self._feed_lock:
                watch = self._store.watch_for(self._folder_id)
                if (not watch or watch.channel_id != channel_id or watch.expires_at <= time()
                        or not watch.token_digest or not compare_digest(watch.token_digest, sha256(token.encode()).hexdigest())
                        or (watch.resource_id is not None and watch.resource_id != resource)):
                    return HTTPStatus.UNAUTHORIZED
                if state == "sync":
                    return HTTPStatus.NO_CONTENT
                # https://developers.google.com/workspace/drive/api/guides/push 의 상태 표와 예시 표기가 다르다.
                if state not in ("change", "changed"):
                    return HTTPStatus.BAD_REQUEST
                if not watch.active:
                    return HTTPStatus.SERVICE_UNAVAILABLE
                return self._consume(watch)
        except (DriveRequestError, sqlite3.Error):
            _LOG.warning("Drive 변경 목록을 확인하지 못했습니다. 마지막으로 저장한 위치에서 다시 읽습니다.")
            return HTTPStatus.SERVICE_UNAVAILABLE

    def _consume(self, watch: Watch) -> HTTPStatus:
        for _ in range(_MAX_PAGES):
            page = self._api.changes(watch.cursor)
            if page.more and page.cursor == watch.cursor:
                return HTTPStatus.SERVICE_UNAVAILABLE
            jobs: list[tuple[CopyJob, str | None]] = []
            for file_id in page.file_ids:
                job = self._store.awaiting_file(watch.folder_id, file_id)
                if job:
                    metadata = self._api.get_file(file_id)
                    if matches_original(metadata, job):
                        jobs.append((job, original_version(metadata)))
            if not self._store.advance_page(watch, page.cursor, jobs):
                return HTTPStatus.SERVICE_UNAVAILABLE
            if not page.more:
                return HTTPStatus.NO_CONTENT
            watch = replace(watch, cursor=page.cursor)
        return HTTPStatus.SERVICE_UNAVAILABLE
