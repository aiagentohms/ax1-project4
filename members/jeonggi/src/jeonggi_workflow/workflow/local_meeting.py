"""M4A 등 로컬 파일을 한 실행의 화자 확인과 초안 생성으로 연결한다."""
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from hashlib import sha256
import logging
from pathlib import Path
import re
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic
from typing import Protocol
from uuid import uuid4

from ..storage.local_meeting import LocalAudioJob, LocalMeetingStore
from ..storage.speech_audit import SpeechAudit
from .extract_contract import ExtractionBackend, ExtractionError, ModelProfile
from .speaker_review import SpeakerReview, prepare_speaker_review
from .speech import AUDIO_FORMATS, MAX_AUDIO_BYTES, SpeechBackend, SpeechError, run_speech

_LOG = logging.getLogger(__name__)
_RUN_ID = re.compile(r"[0-9a-f]{32}")
_UPLOAD_SECONDS = 120
_DRAFT_MAX_BYTES = 8 * 1024 * 1024


class AudioInput(Protocol):
    def read(self, size: int, /) -> bytes: ...


class LocalMeeting:
    def __init__(self, workspace: Path, speech: SpeechBackend, profile: ModelProfile, backend: ExtractionBackend,
                 *, model_session: Callable[[], AbstractContextManager[None]] | None = None) -> None:
        self._workspace = workspace.resolve()
        self._incoming = self._workspace / "incoming"
        self._transcripts = self._workspace / "transcripts"
        for directory in (self._incoming, self._transcripts, self._workspace / "speech-work",
                          self._workspace / "drafts", self._workspace / "basalt-work"):
            if directory.resolve() != directory:
                raise SpeechError("local_workspace_path_changed")
            directory.mkdir(exist_ok=True)
        database = self._workspace / "local-meeting.sqlite3"
        if database.resolve() != database:
            raise SpeechError("local_workspace_path_changed")
        self.store = LocalMeetingStore(database)
        self.review = SpeakerReview(self.store, self._workspace, profile, backend, model_session=model_session)
        self._speech = speech
        self._audit = SpeechAudit(database)
        self._receiving = Lock()

    @staticmethod
    def _remove_input(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
            path.parent.rmdir()
        except OSError:
            _LOG.warning("로컬 입력의 임시 사본을 정리하지 못했습니다.")

    def submit(self, suffix: str, stream: AudioInput, length: int) -> dict[str, str]:
        if suffix not in AUDIO_FORMATS:
            raise SpeechError("unsupported_audio_input")
        if not 0 < length <= MAX_AUDIO_BYTES:
            raise SpeechError("audio_too_large" if length > MAX_AUDIO_BYTES else "audio_empty")
        if not self._receiving.acquire(blocking=False):
            raise SpeechError("local_intake_busy")
        run_id = uuid4().hex
        source = self._incoming / run_id / f"source{suffix}"
        created = keep = False
        deadline = monotonic() + _UPLOAD_SECONDS
        try:
            source.parent.mkdir()
            created = True
            digest = sha256()
            remaining = length
            # 브라우저가 선택한 파일만 스트리밍한다. 전체 파일을 메모리에 올리거나 이름을 기록하지 않는다.
            read = getattr(stream, "read1", stream.read)
            with source.open("xb") as saved:
                while remaining:
                    if monotonic() >= deadline:
                        raise SpeechError("local_audio_timeout")
                    block = read(min(remaining, 1024 * 1024))
                    if not block or len(block) > remaining:
                        raise SpeechError("local_audio_incomplete")
                    saved.write(block)
                    digest.update(block)
                    remaining -= len(block)
            # 접수가 확인되기 전 워커가 접근할 수 없다. DB 쓰기 결과가 불명확하면 사본은 보존한다.
            keep = True
            accepted = self.store.accept(LocalAudioJob(run_id, suffix, digest.hexdigest()))
            keep = accepted["run_id"] == run_id
            return accepted
        except TimeoutError as error:
            raise SpeechError("local_audio_timeout") from error
        except OSError as error:
            raise SpeechError("audio_stage_failed") from error
        finally:
            if created and not keep:
                self._remove_input(source)
            self._receiving.release()

    def speech_status(self, run_id: str) -> dict[str, str | None] | None:
        return self.store.speech_status(run_id)

    def transcribe_one(self) -> bool:
        job = self.store.claim_speech()
        if job is None:
            return False
        review, code = None, None
        source = None
        try:
            if not _RUN_ID.fullmatch(job.run_id) or job.suffix not in AUDIO_FORMATS:
                raise SpeechError("invalid_local_speech_job")
            candidate = self._incoming / job.run_id / f"source{job.suffix}"
            if candidate.resolve() != candidate:
                raise SpeechError("local_workspace_path_changed")
            source = candidate
            dest = self._transcripts / job.run_id
            result = run_speech(source, dest, self._speech, scratch_root=self._workspace / "speech-work",
                                record=self._audit.record, run_id=job.run_id, expected_sha256=job.source_sha256)
            review = prepare_speaker_review(dest, result)
        except (SpeechError, ExtractionError) as error:
            code = error.code
        except Exception:
            code = "local_transcription_failed"
        self.store.finish_speech(job.run_id, review=review, error_code=code)
        if source is not None:
            self._remove_input(source)
        return True

    def draft(self, run_id: str) -> bytes:
        job = self.store.get_review(run_id) if _RUN_ID.fullmatch(run_id) else None
        if job is None or job.status != "SUCCEEDED" or job.draft is None:
            raise ExtractionError("speaker_review_not_found")
        subpath = Path(job.draft)
        parts = subpath.parts
        if (len(parts) != 5 or parts[:2] != ("drafts", run_id) or parts[3] != "r1"
                or parts[4] != f"{run_id}_audio_r1.json"):
            raise ExtractionError("extract_output_unverified")
        path = self._workspace / subpath
        try:
            if path.resolve() != path:
                raise ExtractionError("extract_output_unverified")
            with path.open("rb") as stream:
                data = stream.read(_DRAFT_MAX_BYTES + 1)
        except OSError as error:
            raise ExtractionError("extract_output_unverified") from error
        if not data or len(data) > _DRAFT_MAX_BYTES or sha256(data).hexdigest() != self.store.draft_checksum(run_id, parts[2]):
            raise ExtractionError("extract_output_unverified")
        return data

    @contextmanager
    def running(self) -> Iterator[None]:
        stop = Event()

        def drain() -> None:
            while not stop.is_set():
                try:
                    if self.review.extract_one() or self.transcribe_one():
                        continue
                except sqlite3.Error:
                    _LOG.warning("로컬 작업 상태를 확인하지 못했습니다.")
                stop.wait(0.4)

        thread = Thread(target=drain, name="local-meeting-worker")
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()