"""화자 확인을 검증하고 같은 실행의 로컬 초안만 생성한다."""
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
import json
import logging
import re
from datetime import date as Date
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ..storage.extract_audit import ExtractionAudit
from ..storage.speaker_review import ReviewJob, SpeakerReviewStore
from .extract import run_extraction
from .extract_contract import ExtractionBackend, ExtractionError, ModelProfile
from .extract_input import Attendee, ExtractionInput, ReviewedMeeting, SpeechTranscript, read_speech_transcript, reviewed_audio_input
from .extract_validation import PROMPT_VERSION, SCHEMA_VERSION, parse_model_json
from .speaker_samples import MAX_SAMPLE_BYTES
from .speech import SpeechError, SpeechRun, valid_span

_LOG = logging.getLogger(__name__)
_SAMPLE_DIRECTORY = "speaker-samples"
_RUN_ID = re.compile(r"[0-9a-f]{32}")
RETRYABLE_BASALT_ERRORS = frozenset({"basalt_http_error", "basalt_context_exceeded"})


class _Form(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    date: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    title: str = Field(max_length=256)
    attendees: list[Attendee] = Field(max_length=200)
    mapping: dict[str, str | None] = Field(max_length=10000)

    @field_validator("date")
    @classmethod
    def valid_date(cls, value: str) -> str:
        Date.fromisoformat(value)
        return value

    @field_validator("attendees")
    @classmethod
    def valid_names(cls, attendees: list[Attendee]) -> list[Attendee]:
        for person in attendees:
            name = person.name
            if (name != name.strip() or not name or len(name.splitlines()) != 1
                    or re.fullmatch(r"Speaker\s+[0-9]+|미확인|화자 미확인", name, re.IGNORECASE)):
                raise ValueError("확인된 이름만 입력할 수 있습니다.")
        return attendees


class _SampleRef(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: int = Field(ge=0, lt=80)
    speaker: str
    turn_index: int | None = Field(ge=0, lt=10000)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class _Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    labels: list[str] = Field(max_length=10000)
    samples: list[_SampleRef] = Field(max_length=80)


def prepare_speaker_review(directory: Path, run: SpeechRun) -> tuple[str, str]:
    # 전사와 짧은 구간을 로컬에 먼저 기록한다. SQLite 대기 전에는 검토 화면에 표시하지 않는다.
    transcript, revision = read_speech_transcript(directory / "transcript.json")
    if transcript.run_id != run.run_id:
        raise SpeechError("speaker_review_source_changed")
    labels = list(dict.fromkeys((*run.result.speaker_labels,
                                *(turn.speaker for turn in transcript.segments if turn.speaker is not None))))
    refs: list[_SampleRef] = []
    if run.result.samples:
        with TemporaryDirectory(prefix="review-", dir=directory) as pending:
            staged = Path(pending) / _SAMPLE_DIRECTORY
            staged.mkdir()
            for index, clip in enumerate(run.result.samples):
                if (clip.speaker not in labels or not valid_span(clip.start_ms, clip.end_ms, transcript.audio_ms)
                        or not 0 < len(clip.audio) <= MAX_SAMPLE_BYTES):
                    raise SpeechError("speaker_review_invalid_sample")
                if clip.turn_index is not None:
                    if not 0 <= clip.turn_index < len(transcript.segments):
                        raise SpeechError("speaker_review_invalid_sample")
                    turn = transcript.segments[clip.turn_index]
                    if (turn.speaker != clip.speaker or turn.start_ms is None or turn.end_ms is None
                            or not turn.start_ms <= clip.start_ms < clip.end_ms <= turn.end_ms):
                        raise SpeechError("speaker_review_invalid_sample")
                ref = _SampleRef(id=index, speaker=clip.speaker, turn_index=clip.turn_index, start_ms=clip.start_ms,
                                 end_ms=clip.end_ms, sha256=sha256(clip.audio).hexdigest())
                with (staged / f"{ref.id}.wav").open("xb") as out:
                    out.write(clip.audio)
                refs.append(ref)
            staged.rename(directory / _SAMPLE_DIRECTORY)
    return revision, _Manifest(labels=labels, samples=refs).model_dump_json()


@dataclass(frozen=True, slots=True)
class ReviewModel:
    profile: ModelProfile
    backend: ExtractionBackend
    model_session: Callable[[], AbstractContextManager[None]] | None = None

    @property
    def key(self) -> str:
        settings = [self.profile.model_dump(mode="json"), PROMPT_VERSION, SCHEMA_VERSION, "reviewed-audio-v1"]
        return sha256(json.dumps(settings, sort_keys=True).encode("utf-8")).hexdigest()


class ReviewQueue(Protocol):
    path: Path

    def list_reviews(self) -> list[dict[str, str]]: ...
    def get_review(self, run_id: str) -> ReviewJob | None: ...
    def confirm_review(self, run_id: str, revision: str, confirmation: str, profile_key: str) -> bool: ...
    def claim_review(self) -> ReviewJob | None: ...
    def finish_review(self, run_id: str, *, draft: str | None, error_code: str | None) -> None: ...


class SpeakerReview:
    def __init__(
        self, store: ReviewQueue, runtime_dir: Path, profile: ModelProfile, backend: ExtractionBackend,
        *, model_session: Callable[[], AbstractContextManager[None]] | None = None,
        previous_models: tuple[ReviewModel, ...] = (),
    ) -> None:
        self._store = store
        self._runtime = runtime_dir.resolve()
        self._profile = profile
        self._audit = ExtractionAudit(store.path)
        model = ReviewModel(profile, backend, model_session)
        self._profile_key = model.key
        # 기존 확인은 저장 당시의 프로필로만 처리한다. 다른 프로필로 재실행하지 않는다.
        self._models = {binding.key: binding for binding in (*previous_models, model)}

    def list_runs(self) -> list[dict[str, str]]:
        return self._store.list_reviews()

    def _get(self, run_id: str) -> ReviewJob:
        job = self._store.get_review(run_id) if _RUN_ID.fullmatch(run_id) else None
        if job is None:
            raise ExtractionError("speaker_review_not_found")
        return job

    def _directory(self, job: ReviewJob) -> Path:
        root = self._runtime / "transcripts"
        path = root / job.run_id
        if path.resolve() != path:
            raise ExtractionError("speaker_review_source_changed")
        return path

    def _source(self, job: ReviewJob) -> SpeechTranscript:
        path = self._directory(job) / "transcript.json"
        if path.is_symlink():
            raise ExtractionError("speaker_review_source_changed")
        try:
            transcript, digest = read_speech_transcript(path)
        except ExtractionError as error:
            raise ExtractionError("speaker_review_source_changed") from error
        if transcript.run_id != job.run_id or digest != job.revision:
            raise ExtractionError("speaker_review_source_changed")
        return transcript

    @staticmethod
    def _manifest(job: ReviewJob) -> _Manifest:
        try:
            return _Manifest.model_validate_json(job.samples)
        except ValidationError as error:
            raise ExtractionError("speaker_review_invalid_sample") from error

    def detail(self, run_id: str) -> dict[str, object]:
        job = self._get(run_id)
        saved_model = self._models.get(job.profile_key or "")
        model = saved_model or self._models[self._profile_key]
        result: dict[str, object] = {"run_id": run_id, "status": job.status, "revision": job.revision,
                                     "error_code": job.error_code, "draft": job.draft, "profile": model.profile.alias}
        if job.status == "FAILED" and saved_model is not None:
            result["latest_attempt_failure"] = self._audit.latest_failed_attempt(run_id, saved_model.profile.alias)
        if job.status != "WAITING":
            return result
        transcript = self._source(job)
        manifest = self._manifest(job)
        by_label: dict[str, dict] = {label: {"label": label, "text": None, "samples": []} for label in manifest.labels}
        for turn in transcript.segments:
            if turn.speaker is not None and by_label[turn.speaker]["text"] is None:
                by_label[turn.speaker]["text"] = turn.text[:300]
        for sample in manifest.samples:
            text = transcript.segments[sample.turn_index].text[:300] if sample.turn_index is not None else None
            by_label[sample.speaker]["samples"].append({"id": sample.id, "start_ms": sample.start_ms,
                                                       "end_ms": sample.end_ms, "text": text})
        return {**result, "speakers": list(by_label.values())}

    def layout(self, run_id: str) -> tuple[str, tuple[tuple[str, tuple[int, ...]], ...]]:
        # Slack에는 전사문 대신 익명 라벨과 검증할 샘플 번호만 넘긴다.
        job = self._get(run_id)
        if job.status != "WAITING":
            raise ExtractionError("speaker_review_stale")
        manifest = self._manifest(job)
        clips: dict[str, list[int]] = {label: [] for label in manifest.labels}
        for sample in manifest.samples:
            if sample.speaker not in clips:
                raise ExtractionError("speaker_review_invalid_sample")
            clips[sample.speaker].append(sample.id)
        return job.revision, tuple((label, tuple(ids)) for label, ids in clips.items())

    def sample(self, run_id: str, index: int) -> bytes:
        job = self._get(run_id)
        ref = next((item for item in self._manifest(job).samples if item.id == index), None) if job.status == "WAITING" else None
        if ref is None:
            raise ExtractionError("speaker_review_not_found")
        self._source(job)
        path = self._directory(job) / _SAMPLE_DIRECTORY / f"{index}.wav"
        if path.resolve() != path:
            raise ExtractionError("speaker_review_invalid_sample")
        try:
            with path.open("rb") as data:
                audio = data.read(MAX_SAMPLE_BYTES + 1)
        except OSError as error:
            raise ExtractionError("speaker_review_invalid_sample") from error
        if len(audio) > MAX_SAMPLE_BYTES or sha256(audio).hexdigest() != ref.sha256:
            raise ExtractionError("speaker_review_invalid_sample")
        return audio

    def _request(self, job: ReviewJob, form: _Form) -> ExtractionInput:
        if form.revision != job.revision:
            raise ExtractionError("speaker_review_stale")
        if set(form.mapping) != set(self._manifest(job).labels):
            raise ExtractionError("speaker_review_invalid_mapping")
        meeting = ReviewedMeeting(meeting_id=job.run_id, title=form.title, date=Date.fromisoformat(form.date),
                                  meeting_type="", attendees=form.attendees)
        return reviewed_audio_input(meeting, self._source(job), job.revision, form.mapping)

    def confirm(self, run_id: str, raw: bytes) -> ReviewJob:
        job = self._get(run_id)
        try:
            form = _Form.model_validate(parse_model_json(raw.decode("utf-8"), allow_fence=False)[0])
        except (ValueError, RecursionError) as error:
            raise ExtractionError("speaker_review_invalid_form") from error
        self._request(job, form)
        snapshot = json.dumps(form.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        key = self._profile_key
        if job.profile_key and job.profile_key in self._models and job.confirmation == snapshot:
            key = job.profile_key
        if not self._store.confirm_review(run_id, job.revision, snapshot, key):
            raise ExtractionError("speaker_review_stale")
        return self._get(run_id)

    def extract_one(self) -> bool:
        job = self._store.claim_review()
        if job is None:
            return False
        draft, code = None, None
        try:
            model = self._models.get(job.profile_key or "")
            if job.confirmation is None or model is None:
                raise ExtractionError("speaker_review_profile_changed")
            form = _Form.model_validate_json(job.confirmation)
            request = self._request(job, form)
            product = run_extraction(request, model.profile, model.backend, audit=self._audit,
                                     output_dir=self._runtime / "drafts", trial=1, run_id=job.run_id,
                                     model_session=model.model_session)
            draft = product.relative_to(self._runtime).as_posix()
        except ExtractionError as error:
            code = error.code
        except Exception:
            code = "speaker_review_extract_failed"
        self._store.finish_review(job.run_id, draft=draft, error_code=code)
        if code:
            _LOG.warning("로컬 초안을 완료하지 못했습니다. SQLite 상태를 확인하세요.")
        return True

    def retry_failed(
        self, run_id: str, profile: ModelProfile, backend: ExtractionBackend, *,
        model_session: Callable[[], AbstractContextManager[None]] | None = None,
    ) -> Path:
        """별도 운영자가 요청한 복구만 처리한다. 콜백·자동 워커에서는 호출하지 않는다."""
        job = self._get(run_id)
        if not isinstance(self._store, SpeakerReviewStore):
            raise ExtractionError("speaker_review_retry_not_allowed")
        if job.status != "FAILED" or job.profile_key != self._profile_key or job.confirmation is None:
            raise ExtractionError("speaker_review_retry_not_allowed")
        original = self._profile
        if job.error_code in {"extract_invalid_owner", "basalt_start_exited"}:
            if original.runtime != "basalt" or profile != original:
                raise ExtractionError("speaker_review_retry_profile_invalid")
        else:
            if job.error_code not in RETRYABLE_BASALT_ERRORS:
                raise ExtractionError("speaker_review_retry_not_allowed")
            budgets = {"context_tokens", "timeout_seconds"}
            if (original.runtime != "basalt" or profile.context_tokens <= original.context_tokens
                    or original.model_dump(exclude=budgets) != profile.model_dump(exclude=budgets)):
                raise ExtractionError("speaker_review_retry_profile_invalid")
        try:
            form = _Form.model_validate_json(job.confirmation)
        except ValidationError:
            raise ExtractionError("speaker_review_invalid_form") from None
        request = self._request(job, form)
        if not self._store.failed_attempt_matches(job, alias=profile.alias, model=profile.model_id,
                input_digest=request.input_sha256, prompt_version=PROMPT_VERSION, schema_version=SCHEMA_VERSION):
            raise ExtractionError("speaker_review_retry_not_allowed")
        product = run_extraction(request, profile, backend, audit=self._audit, output_dir=self._runtime / "drafts",
                                 trial=2, run_id=job.run_id, model_session=model_session)
        draft = product.relative_to(self._runtime).as_posix()
        if not self._store.finish_retry(job, alias=profile.alias, input_digest=request.input_sha256, draft=draft):
            current = self._get(job.run_id)
            if current.status != "SUCCEEDED" or current.draft != draft:
                raise ExtractionError("speaker_review_retry_state_changed")
        return product
