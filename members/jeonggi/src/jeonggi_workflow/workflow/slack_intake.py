"""Slack 상호작용을 접수 결정과 명시적으로 승인한 복사 예약에 연결한다."""

import json
import logging
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from http import HTTPStatus
from time import time
from typing import Final, TYPE_CHECKING, cast
from urllib.parse import parse_qs

from slack_sdk.signature import SignatureVerifier

from ..config import SlackSettings
from ..integrations.slack import (
    ACTION_ID, AUDIO_TYPES, DATE_BLOCK, DECISION_BLOCK, DM_ACCEPT, FILE_BLOCK, MODAL_ID, SHORTCUT_ID,
    SlackIntakeAPI, SlackRequestError, intake_modal,
)
from ..integrations.slack import MAX_AUDIO_BYTES as MAX_AUDIO_BYTES
from ..storage.slack_intake import IntakeDecision, IntakeStore
from .drive_intake import DriveIntake

if TYPE_CHECKING:
    from .slack_review import SlackReview

POLICY_VERSION: Final = "slack-local-only-v1"
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CallbackResult:
    status: HTTPStatus = HTTPStatus.OK
    payload: dict[str, object] | None = None
    after_ack: Callable[[], None] | None = None


def _object(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _value(values: dict[str, object], block: str, kind: str) -> dict[str, object]:
    action = _object(_object(values.get(block)).get(ACTION_ID))
    return action if action.get("type") == kind else {}


def _error(block: str, message: str) -> CallbackResult:
    # https://docs.slack.dev/surfaces/modals/#displaying_errors
    return CallbackResult(payload={"response_action": "errors", "errors": {block: message}})


class SlackIntake:
    def __init__(
        self, settings: SlackSettings, store: IntakeStore, api: SlackIntakeAPI, *, drive: DriveIntake | None = None,
        review: "SlackReview | None" = None, private_meeting: bool = False,
    ) -> None:
        if drive and drive.store.path.resolve() != store.path.resolve():
            raise ValueError("Slack 접수와 Drive 예약은 같은 SQLite에 있어야 합니다.")
        self._settings = settings
        self._store = store
        self._api = api
        self._drive = drive
        if review is not None and (drive is None or not drive.speaker_review
                                   or not review.matches(settings, store.path, drive.folder_id)):
            raise ValueError("Slack DM 검토는 같은 승인 범위의 전사·화자 확인 경로가 필요합니다.")
        self._review = review
        self._private_meeting = private_meeting
        self._policy = drive.policy if drive else POLICY_VERSION
        # https://docs.slack.dev/authentication/verifying-requests-from-slack/
        self._verifier = SignatureVerifier(settings.signing_secret)

    def handle(self, body: bytes, headers: Mapping[str, str]) -> CallbackResult:
        # https://docs.slack.dev/interactivity/handling-user-interaction/
        normalized = {key.lower(): value for key, value in headers.items()}
        timestamp = normalized.get("x-slack-request-timestamp", "")
        if not (timestamp.isascii() and timestamp.isdecimal() and len(timestamp) <= 12):
            return CallbackResult(HTTPStatus.UNAUTHORIZED)
        try:
            signed = self._verifier.is_valid_request(body, normalized)
        except (ValueError, TypeError):
            signed = False
        if not signed:
            return CallbackResult(HTTPStatus.UNAUTHORIZED)

        try:
            form = parse_qs(body.decode("utf-8"), strict_parsing=True, max_num_fields=4,
                            errors="strict", keep_blank_values=True)
            (raw,) = form.get("payload", [])
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            return CallbackResult(HTTPStatus.BAD_REQUEST)
        if not isinstance(payload, dict):
            return CallbackResult(HTTPStatus.BAD_REQUEST)

        kind = payload.get("type")
        if kind not in ("shortcut", "view_submission") and not (kind == "block_actions" and self._review):
            # 닫기나 일반 파일 공유는 승인·거절이 아니다.
            return CallbackResult()
        app_id = payload.get("api_app_id")
        if (
            _object(payload.get("team")).get("id") != self._settings.team_id
            or app_id not in (None, self._settings.app_id)
            or (kind != "shortcut" and app_id != self._settings.app_id)
        ):
            return CallbackResult(HTTPStatus.FORBIDDEN)
        try:
            if self._review and self._review.assignments and kind != "shortcut":
                result = self._review.assignments.handle(payload)
                if result is not None:
                    return result
            if _object(payload.get("user")).get("id") != self._settings.approver_user_id:
                return CallbackResult(HTTPStatus.FORBIDDEN)
            if self._review and (kind == "block_actions" or (kind == "view_submission"
                    and _object(payload.get("view")).get("callback_id") != MODAL_ID)):
                return self._review.handle(payload)
            return self._shortcut(payload) if kind == "shortcut" else self._submission(payload)
        except sqlite3.Error:
            _LOG.warning("Slack 접수 기록을 확인하지 못했습니다.")
            return CallbackResult(HTTPStatus.SERVICE_UNAVAILABLE)

    def _shortcut(self, payload: dict[str, object]) -> CallbackResult:
        # https://docs.slack.dev/reference/interaction-payloads/shortcuts-interaction-payload/
        if payload.get("callback_id") != SHORTCUT_ID:
            return CallbackResult()
        trigger = payload.get("trigger_id")
        if not isinstance(trigger, str) or not trigger or not trigger.isascii() or len(trigger) > 512:
            return CallbackResult(HTTPStatus.BAD_REQUEST)
        run_id = self._store.begin(
            sha256(trigger.encode("utf-8")).hexdigest(), self._settings.team_id,
            self._settings.approver_user_id, self._policy,
        )
        if run_id is None:
            return CallbackResult()
        return CallbackResult(after_ack=lambda: self._open_modal(run_id, trigger))

    def _open_modal(self, run_id: str, trigger: str) -> None:
        # 대기 기록은 이미 커밋됐다. ACK 뒤 단기 trigger를 한 번만 사용한다.
        try:
            folder_id = self._drive.folder_id if self._drive else None
            view_id = self._api.open_modal(trigger, intake_modal(
                run_id, drive_folder_id=folder_id, transcribe=bool(self._drive and self._drive.transcribe),
                speaker_review=bool(self._drive and self._drive.speaker_review),
                dm_review=self._review is not None, private_meeting=self._private_meeting,
            ))
            self._store.record_view(run_id, view_id)
        except (SlackRequestError, sqlite3.Error):
            _LOG.warning("Slack 접수 모달이 열린 것을 확인하지 못했습니다.")
            try:
                self._store.fail_to_open(run_id)
            except sqlite3.Error:
                _LOG.warning("모달 열기 실패를 SQLite에 기록하지 못했습니다.")

    def _submission(self, payload: dict[str, object]) -> CallbackResult:
        # https://docs.slack.dev/reference/interaction-payloads/view-interactions-payload/
        view = _object(payload.get("view"))
        if view.get("callback_id") != MODAL_ID:
            return CallbackResult()
        run_id, view_id = view.get("private_metadata"), view.get("id")
        if (not isinstance(run_id, str) or len(run_id) != 32
                or any(char not in "0123456789abcdef" for char in run_id)
                or not isinstance(view_id, str) or not view_id):
            return CallbackResult(HTTPStatus.BAD_REQUEST)
        run = self._store.get(run_id)
        if not run or (run.team_id, run.user_id, run.policy_version) != (
            self._settings.team_id, self._settings.approver_user_id, self._policy,
        ):
            return CallbackResult(HTTPStatus.FORBIDDEN)
        if run.view_id != view_id:
            return CallbackResult(HTTPStatus.FORBIDDEN)
        values = _object(_object(view.get("state")).get("values"))
        option = _object(_value(values, DECISION_BLOCK, "radio_buttons").get("selected_option"))
        choice = option.get("value")
        dm_app_id = self._settings.app_id if choice == DM_ACCEPT and self._review else None
        if choice not in ("accept", "reject") and dm_app_id is None:
            return _error(DECISION_BLOCK, "접수 또는 접수 거절을 선택해 주세요.")
        decision: IntakeDecision = "REJECTED" if choice == "reject" else "APPROVED"
        if run.status == decision:
            return self._after_decision(run_id, decision)
        if run.status != "WAITING_APPROVAL" or run.expires_at <= time():
            return _error(DECISION_BLOCK, "이미 처리됐거나 시간이 지난 접수입니다.")

        file_id = meeting_date = None
        if decision == "APPROVED":
            if self._drive and not self._drive.ready():
                return _error(DECISION_BLOCK, "Drive 변경 알림 구독을 확인한 뒤 다시 제출해 주세요.")
            # https://github.com/slackapi/bolt-js/blob/main/src/types/view/index.ts
            files = _value(values, FILE_BLOCK, "file_input").get("files")
            selected_id = _object(files[0]).get("id") if isinstance(files, list) and len(files) == 1 else None
            if not isinstance(selected_id, str) or not selected_id:
                return _error(FILE_BLOCK, "녹음 한 파일을 첨부해 주세요.")
            if not (self._drive and self._drive.speaker_review):
                selected_date = _value(values, DATE_BLOCK, "datepicker").get("selected_date")
                try:
                    if not isinstance(selected_date, str) or date.fromisoformat(selected_date).isoformat() != selected_date:
                        return _error(DATE_BLOCK, "회의 날짜를 선택해 주세요.")
                    meeting_date = selected_date
                except ValueError:
                    return _error(DATE_BLOCK, "회의 날짜를 선택해 주세요.")
            try:
                uploaded = self._api.file_info(selected_id)
            except SlackRequestError:
                return _error(FILE_BLOCK, "파일 정보를 확인할 수 없습니다. 잠시 뒤 다시 제출해 주세요.")
            if not (
                uploaded.file_id == selected_id and uploaded.user_id == run.user_id
                and uploaded.hosted and uploaded.mime_type in AUDIO_TYPES
                and 0 < uploaded.size <= MAX_AUDIO_BYTES
            ):
                return _error(FILE_BLOCK, "본인이 올린 100 MB 이하의 지원 오디오 파일이 필요합니다.")
            file_id = selected_id
            if self._drive:
                if self._drive.approve(run, uploaded, meeting_date, dm_review_app=dm_app_id):
                    return self._after_decision(run_id, decision)
                current = self._store.get(run_id)
                if current and current.status == decision:
                    return self._after_decision(run_id, decision)
                return _error(DECISION_BLOCK, "이미 접수된 파일인지 또는 Drive 구독이 유효한지 확인해 주세요.")

        if self._store.decide(run, decision, file_id=file_id, meeting_date=meeting_date):
            return CallbackResult()
        current = self._store.get(run_id)
        if current and current.status == decision:
            return CallbackResult()
        return _error(DECISION_BLOCK, "이미 처리됐거나 시간이 지난 접수입니다.")

    def _after_decision(self, run_id: str, decision: IntakeDecision) -> CallbackResult:
        drive = self._drive
        if drive and decision == "APPROVED":
            return CallbackResult(after_ack=lambda: drive.copy(run_id))
        return CallbackResult()
