"""Drive 변경으로 확인된 원본만 별도 워커에서 로컬 전사한다."""

import logging
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

from ..integrations.drive import DriveAPI, DriveRequestError, recording_suffix
from ..integrations.slack import AUDIO_TYPES, MAX_AUDIO_BYTES
from ..storage.drive_intake import DriveStore, DriveTranscriptionJob
from ..storage.speech_audit import SpeechAudit
from ..storage.speaker_review import SpeakerReviewStore
from .drive_intake import matches_original, original_version
from .extract_contract import ExtractionError
from .speech import SpeechBackend, SpeechError, SpeechRun, StageTrace, run_speech

_LOG = logging.getLogger(__name__)


class DriveTranscriber:
    def __init__(
        self, store: DriveStore, api: DriveAPI, folder_id: str, backend: SpeechBackend, *, runtime_dir: Path,
        speaker_reviews: SpeakerReviewStore | None = None,
    ) -> None:
        if speaker_reviews and (speaker_reviews.path.resolve() != store.path.resolve()
                                or speaker_reviews.folder_id != folder_id):
            raise ValueError("전사와 화자 확인은 같은 SQLite와 승인 폴더를 사용해야 합니다.")
        self._store = store
        self._speaker_reviews = speaker_reviews
        self._api = api
        self._folder_id = folder_id
        self._backend = backend
        self._work = runtime_dir / "speech-work"
        self._results = runtime_dir / "transcripts"
        self._audit = SpeechAudit(store.path)

    @contextmanager
    def running(self, *, extract_one: Callable[[], bool] | None = None) -> Iterator[None]:
        stop = Event()
        thread = Thread(target=self._drain, args=(stop, extract_one), name="drive-transcription")
        thread.start()
        try:
            yield
        finally:
            # 종료 요청 뒤 새 작업을 받지 않고, 이미 시작한 작업은 모델 시간 상한 안에서 마친다.
            stop.set()
            thread.join()

    def _drain(self, stop: Event, extract_one: Callable[[], bool] | None) -> None:
        while not stop.is_set():
            try:
                if (extract_one and extract_one()) or self.run_one():
                    continue
            except sqlite3.Error:
                _LOG.warning("Drive 전사 상태를 SQLite에서 확인하지 못했습니다.")
            stop.wait(0.5)

    def run_one(self) -> bool:
        job = self._store.claim_transcription(self._folder_id, speaker_review=self._speaker_reviews is not None)
        if job is None:
            return False
        code = None
        try:
            run = self._process(job)
            if self._speaker_reviews:
                from .speaker_review import prepare_speaker_review

                revision, samples = prepare_speaker_review(self._results / run.run_id, run)
                self._speaker_reviews.finish_ready(run.run_id, revision, samples)
                return True
        except (SpeechError, ExtractionError) as error:
            code = error.code
        except Exception:
            # 외부 응답, 경로, 원문을 실패 메시지에 복제하지 않는다.
            code = "drive_transcription_failed"
        self._store.finish_transcription(job.copy.run_id, error_code=code)
        if code is not None:
            _LOG.warning("Drive 전사를 완료하지 못했습니다. SQLite 감사 기록을 확인하세요.")
        return True

    def _require_original(self, job: DriveTranscriptionJob, file_id: str, *, previous_version: str | None = None) -> str:
        item = self._api.get_file(file_id)
        caps = item.get("capabilities") if item else None
        origin = self._store.verified_origin(job)
        version = original_version(item)
        if (not matches_original(item, replace(job.copy, run_id=origin)) or version is None
                or not isinstance(caps, dict) or caps.get("canDownload") is not True):
            raise SpeechError("drive_original_changed")
        checksum = item.get("sha256Checksum") if item else None
        # https://developers.google.com/workspace/drive/api/reference/rest/v3/files#File
        # version에는 콘텐츠 외 변경도 들어간다. 증가한 버전은 Drive 체크섬이 승인 바이트와 같을 때만 허용한다.
        if (int(version) < int(previous_version or job.drive_version)
                or ((checksum is not None or version != job.drive_version) and checksum != job.source_sha256)):
            raise SpeechError("drive_original_changed")
        return version

    def _download(self, job: DriveTranscriptionJob, source: Path) -> None:
        copy = job.copy
        if copy.drive_file_id is None:
            raise SpeechError("drive_original_missing")
        try:
            self._api.require_sandbox_folder(copy.folder_id)
            before = self._require_original(job, copy.drive_file_id)
            with source.open("xb") as stream:
                self._api.download_original(copy.drive_file_id, stream, size=copy.size)
            self._require_original(job, copy.drive_file_id, previous_version=before)
            self._api.require_sandbox_folder(copy.folder_id)
            with source.open("rb") as stream:
                digest = file_digest(stream, "sha256").hexdigest()
            if source.stat().st_size != copy.size or digest != job.source_sha256:
                raise SpeechError("drive_audio_mismatch")
        except DriveRequestError as error:
            raise SpeechError("drive_download_failed") from error
        except OSError as error:
            raise SpeechError("drive_download_io_failed") from error

    def _process(self, job: DriveTranscriptionJob) -> SpeechRun:
        copy = job.copy
        if (not re.fullmatch(r"[0-9a-f]{32}", copy.run_id) or copy.mime_type not in AUDIO_TYPES
                or not 0 < copy.size <= MAX_AUDIO_BYTES):
            raise SpeechError("invalid_drive_transcription_job")
        work = self._work.resolve()
        work.mkdir(parents=True, exist_ok=True)
        trace = StageTrace(copy.run_id, job.source_sha256, self._audit.record)
        with TemporaryDirectory(prefix="drive-source-", dir=work) as temp:
            source = Path(temp) / ("original" + recording_suffix(copy.mime_type))
            trace.step("drive_download", lambda: self._download(job, source))
            self._results.mkdir(parents=True, exist_ok=True)
            return run_speech(source, self._results / copy.run_id, self._backend, scratch_root=work,
                              record=self._audit.record, run_id=copy.run_id, expected_sha256=job.source_sha256)
