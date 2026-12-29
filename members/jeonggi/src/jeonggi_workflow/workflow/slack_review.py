"""같은 실행의 Slack 상태, 화자 확인과 별도 Notion 게시 결정을 연결한다."""
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date
from hashlib import sha256
from http import HTTPStatus
import json
import logging
from pathlib import Path
import re
import sqlite3
from threading import Event, Thread
from time import time

from ..config import Settings, SlackSettings, read_notion_env
from ..integrations.notion import NotionClient, NotionError
from ..integrations.slack import SlackRequestError, SlackWebAPI
from ..integrations.slack_review import Blocks, Clip, DMShareError, MAX_DM_CLIPS, SlackReviewAPI, SlackReviewWebAPI
from ..storage.notion_publish import NotionPublishStore, PublishError, PublishOutcome
from .draft_editor import EDIT, EDIT_VIEW, edit_view, parse_edits, FieldError
from ..storage.slack_review import DMRun, ReviewView, SlackReviewStore, ViewKind
from .extract_contract import ExtractionError
from .notion_publish import NotionPublisher
from .slack_intake import CallbackResult, _error, _object, _value
from .slack_review_views import (
    MAX_MODAL_SPEAKERS, NOTION_VIEW, OPEN_DRAFT, OPEN_SPEAKERS, PUBLISH_DECISION, REVIEW_DATE, REVIEW_TITLE,
    SHARE_SAMPLES, SPEAKER_VIEW, button, notion_view, plain, section, speaker_view,
)
from .speaker_review import SpeakerReview

_LOG = logging.getLogger(__name__)
_RUN = re.compile(r"[a-f0-9]{32}")
_TICKET = re.compile(r"[a-f0-9]{64}")
_CODE = re.compile(r"[a-z0-9_]{1,64}")
_NEXT = {
    "edit_too_large": "전체 항목을 표시할 수 없어 열지 않았습니다. 원본은 변경되지 않았습니다.",
    "edit_empty": "추출된 할 일이 없습니다.",
    "publish_stale": "다른 검토가 열렸거나 버전이 바뀌었습니다. DM에서 초안을 다시 열어 확인하세요.",
    "publish_draft_unverified": "로컬 초안과 검증 기록이 일치하지 않아 게시하지 않았습니다. 이 실행의 파일과 감사 기록을 확인하세요.",
    "publish_duplicate_tasks": "같은 할 일·담당·기한이 있습니다. 로컬 게시 검토에서 대상 업무를 선택하세요.",
    "publish_plan_too_large": "게시 항목 수가 시험 경로의 상한을 넘었습니다. 로컬 검토에서 범위를 확인하세요.",
    "slack_preview_too_large": "초안을 잘라서 승인받지 않습니다. 로컬 Notion 게시 검토에서 전체 내용을 확인하세요.",
    "slack_speaker_limit": "화자가 많아 Slack 팝업을 열지 않았습니다. 로컬 화자 검토를 사용하세요.",
    "slack_modal_not_opened": "검토 화면이 열리지 않았습니다. DM의 버튼을 다시 누르거나 로컬 화면을 사용하세요.",
}


def slack_actor(settings: SlackSettings) -> str:
    return f"slack:{settings.team_id}:{settings.app_id}:{settings.approver_user_id}"


def configure_slack_review(settings: Settings, slack: SlackSettings, intake: SlackWebAPI, folder_id: str,
                           speaker: SpeakerReview, *, allow_samples: bool, notion_env: Path | None) -> "SlackReview":
    api = SlackReviewWebAPI(slack, intake)
    api.check(samples=allow_samples)
    publisher = None
    if notion_env is not None:
        target = read_notion_env(notion_env)
        if target.get("NOTION_SLACK_APPROVER_USER_ID") != slack.approver_user_id:
            raise ValueError("notion_slack_approver_mismatch")
        try:
            client = NotionClient(target.get("NOTION_API_TOKEN") or "", target.get("NOTION_TEST_DATA_SOURCE_ID") or "")
            client.check()
            publisher = NotionPublisher(settings.runtime_dir, client, slack_actor(slack))
        except (NotionError, PublishError) as error:
            raise ValueError(str(error)) from None
    store = SlackReviewStore(settings.sqlite_path, slack, folder_id)
    return SlackReview(store, api, speaker, publisher=publisher, allow_samples=allow_samples)


def _code(value: str | None) -> str:
    return value if value and _CODE.fullmatch(value) else "unknown"


class SlackReview:
    def __init__(self, store: SlackReviewStore, api: SlackReviewAPI, speaker: SpeakerReview, *,
                 publisher: NotionPublisher | None = None, allow_samples: bool = False) -> None:
        self._store, self._api, self._speaker = store, api, speaker
        self._publisher, self._allow_samples = publisher, allow_samples
        self._drafts = NotionPublishStore(store.path.parent)
        self._actor = f"slack:{store.team_id}:{store.app_id}:{store.user_id}"
        if publisher and (publisher.approver != self._actor or publisher.store.path != store.path.resolve()):
            raise ValueError("Slack 게시 승인은 같은 SQLite와 명시적으로 지정한 검토 계정이 필요합니다.")

        from .assignments import Assignments
        self.assignments = Assignments(store, api, publisher, self._actor) if publisher else None

    def matches(self, settings: SlackSettings, path: Path, folder_id: str) -> bool:
        return self._actor == slack_actor(settings) and self._store.path.resolve() == path.resolve() and self._store.folder_id == folder_id

    def handle(self, payload: dict[str, object]) -> CallbackResult:
        # SlackIntake에서 원문 서명, 앱, 워크스페이스, 사용자 검증 후에만 호출한다.
        return self._button(payload) if payload.get("type") == "block_actions" else self._submission(payload)

    def _button(self, payload: dict[str, object]) -> CallbackResult:
        actions = payload.get("actions")
        action = _object(actions[0]) if isinstance(actions, list) and len(actions) == 1 else {}
        name, run_id = action.get("action_id"), action.get("value")
        if name not in (OPEN_SPEAKERS, OPEN_DRAFT, SHARE_SAMPLES, EDIT) or action.get("type") != "button":
            return CallbackResult()
        if not isinstance(run_id, str) or not _RUN.fullmatch(run_id):
            return CallbackResult(HTTPStatus.BAD_REQUEST)
        run = self._store.get_dm(run_id)
        container = _object(payload.get("container"))
        if (not run or run.delivery != "ACTIVE" or container.get("type") != "message"
                or container.get("is_ephemeral") is True
                or container.get("channel_id") != run.channel or container.get("message_ts") != run.message_ts
                or _object(payload.get("channel")).get("id") != run.channel
                or _object(payload.get("message")).get("ts") != run.message_ts):
            return CallbackResult(HTTPStatus.FORBIDDEN)
        if name == SHARE_SAMPLES:
            if not self._allow_samples:
                return CallbackResult(HTTPStatus.FORBIDDEN)
            if run.review_state == "WAITING" and run.revision:
                self._store.approve_samples(run_id, run.revision)
            return CallbackResult()
        kind: ViewKind = "speaker" if name == OPEN_SPEAKERS else "edit" if name == EDIT else "notion"
        if kind == "edit" and (run.review_state != "SUCCEEDED" or run.decision_pending):
            return CallbackResult()
        if ((kind == "speaker" and run.review_state != "WAITING")
                or (kind == "notion" and (not self._publisher or run.review_state != "SUCCEEDED" or run.decision_pending))):
            return CallbackResult()
        trigger = payload.get("trigger_id")
        if not isinstance(trigger, str) or not trigger or not trigger.isascii() or len(trigger) > 512:
            return CallbackResult(HTTPStatus.BAD_REQUEST)
        ticket = sha256(trigger.encode("ascii")).hexdigest()
        if not self._store.reserve_view(run_id, ticket, kind):
            return CallbackResult()
        return CallbackResult(after_ack=lambda: self._open(run, kind, ticket, trigger))

    def _open(self, run: DMRun, kind: ViewKind, ticket: str, trigger: str) -> None:
        nonce = None
        try:
            if kind == "speaker":
                revision, layout = self._speaker.layout(run.run_id)
                if len(layout) > MAX_MODAL_SPEAKERS:
                    raise PublishError("slack_speaker_limit")
                view = speaker_view(ticket, layout)
            elif kind == "edit":
                draft = self._drafts.draft(run.run_id)
                view = edit_view(ticket, draft, self._drafts.pending_reason(run.run_id))
                revision = draft.stamp.key
            else:
                assert self._publisher is not None
                plan = self._publisher.preview(run.run_id, self._actor)
                view = notion_view(ticket, plan)
                self._publisher.stage(plan, self._actor)
                revision, nonce = plan.revision, plan.nonce
            # https://docs.slack.dev/reference/methods/views.open/ — ACK 뒤 짧은 trigger로 한 번만 연다.
            vid = self._api.open_modal(trigger, view)
            self._store.bind_view(ticket, vid, revision, nonce)
            self._store.notice(run.run_id, None)
        except (ExtractionError, PublishError, SlackRequestError, sqlite3.Error) as error:
            code = str(error) if isinstance(error, PublishError) else "slack_modal_not_opened"
            self._store.notice(run.run_id, _code(code))
            _LOG.warning("Slack 검토 팝업을 완료하지 못했습니다.")

    def _submission(self, payload: dict[str, object]) -> CallbackResult:
        view = _object(payload.get("view"))
        callback = view.get("callback_id")
        if callback not in (SPEAKER_VIEW, NOTION_VIEW, EDIT_VIEW):
            return CallbackResult()
        ticket = view.get("private_metadata")
        if not isinstance(ticket, str) or not _TICKET.fullmatch(ticket):
            return CallbackResult(HTTPStatus.BAD_REQUEST)
        saved = self._store.get_view(ticket)
        if (not saved or saved.view_id != view.get("id")
                or callback != {"speaker": SPEAKER_VIEW, "edit": EDIT_VIEW, "notion": NOTION_VIEW}.get(saved.kind)):
            return CallbackResult(HTTPStatus.FORBIDDEN)
        run = self._store.get_dm(saved.run_id)
        if not run or run.delivery != "ACTIVE":
            return CallbackResult(HTTPStatus.FORBIDDEN)
        if saved.state != "OPEN":
            return CallbackResult()
        values = _object(_object(view.get("state")).get("values"))
        if saved.kind == "edit":
            try:
                draft = self._drafts.draft(run.run_id)
                if saved.revision != draft.stamp.key or not saved.view_id:
                    raise PublishError("publish_stale")
                updated = parse_edits(draft, values)
                self._drafts.save_actions(run.run_id, ticket, saved.view_id, draft.stamp.key, self._actor, updated)
            except FieldError as err:
                return _error(err.block, str(err))
            except (PublishError, sqlite3.Error):
                return _error("task_0", "버전이나 게시 상태가 바뀌었거나 시간이 지났습니다. DM에서 다시 여세요.")
            return CallbackResult()
        anchor = REVIEW_DATE if saved.kind == "speaker" else PUBLISH_DECISION
        if time() >= saved.expires_at:
            return _error(anchor, "검토 시간이 지났습니다. DM에서 새 화면을 여세요.")
        if saved.kind == "speaker":
            return self._confirm(saved, values)
        if self._publisher is None:
            return CallbackResult(HTTPStatus.FORBIDDEN)
        selected = _object(_value(values, PUBLISH_DECISION, "radio_buttons").get("selected_option")).get("value")
        if selected == "hold":
            if not self._store.hold_publication(saved):
                return _error(PUBLISH_DECISION, "최신 게시 검토를 다시 여세요.")
            return CallbackResult()
        if isinstance(selected, str) and selected in ("revise", "reject"):
            reason = _value(values, "publish_reason", "plain_text_input").get("value")
            if not isinstance(reason, str) or not reason.strip() or not reason.isprintable() or len(reason) > 500:
                return _error("publish_reason", "수정 요청 또는 종료 사유를 한 줄로 500자 이내로 입력하세요.")
            try:
                plan = self._publisher.preview(run.run_id, self._actor, nonce=saved.nonce)
                if not saved.nonce or plan.revision != saved.revision:
                    raise PublishError("publish_stale")
                if selected == "revise":
                    # 수정 화면을 열 수 없는 초안을 수정 대기로 잠그지 않는다.
                    edit_view(ticket, self._drafts.draft(run.run_id), reason.strip())
                self._drafts.feedback(run.run_id, ticket, plan.stamp, plan.revision,
                                      self._actor, selected, reason.strip())
            except (PublishError, sqlite3.Error) as exc:
                if str(exc) in ("edit_empty", "edit_too_large"):
                    return _error(PUBLISH_DECISION, "Slack에서 수정할 수 없는 초안입니다. 게시 보류를 선택하세요.")
                return _error(PUBLISH_DECISION, "최신 게시 검토를 다시 여세요.")
            return CallbackResult()
        if selected != "approve":
            return _error(PUBLISH_DECISION, "승인, 수정 요청, 보류 또는 종료를 선택하세요.")
        if not self._store.queue_decision(saved, "approve"):
            return _error(PUBLISH_DECISION, "검토 시간이 지났습니다. DM에서 새 화면을 여세요.")
        return CallbackResult()

    def _confirm(self, view: ReviewView, values: dict[str, object]) -> CallbackResult:
        meeting_date = _value(values, REVIEW_DATE, "datepicker").get("selected_date")
        try:
            if not isinstance(meeting_date, str) or date.fromisoformat(meeting_date).isoformat() != meeting_date:
                raise ValueError()
        except ValueError:
            return _error(REVIEW_DATE, "회의 날짜를 선택해 주세요.")
        title = _value(values, REVIEW_TITLE, "plain_text_input").get("value")
        try:
            revision, layout = self._speaker.layout(view.run_id)
            if revision != view.revision or len(layout) > MAX_MODAL_SPEAKERS:
                raise ExtractionError("speaker_review_stale")
            mapping: dict[str, str | None] = {}
            for index, (label, _) in enumerate(layout):
                block = f"speaker_{index}"
                value = _value(values, block, "plain_text_input").get("value")
                name = value.strip() if isinstance(value, str) else ""
                if (len(name) > 128 or any(not char.isprintable() for char in name)
                        or re.fullmatch(r"Speaker\s+[0-9]+|미확인|화자 미확인", name, re.IGNORECASE)):
                    return _error(block, "확인된 이름만 입력하세요. 미확인 화자는 비워 두세요.")
                mapping[label] = name or None
            names = dict.fromkeys(name for name in mapping.values() if name)
            raw = json.dumps({"revision": revision, "date": meeting_date, "title": title.strip() if isinstance(title, str) else "",
                              "attendees": [{"name": name, "role": ""} for name in names], "mapping": mapping},
                             ensure_ascii=False).encode("utf-8")
            self._speaker.confirm(view.run_id, raw)
            self._store.finish_speaker(view)
        except (ExtractionError, ValueError):
            return _error(REVIEW_DATE, "입력 또는 전사 버전이 유효하지 않습니다. 최신 화자 확인 화면이나 로컬 검토를 사용하세요.")
        return CallbackResult()

    @contextmanager
    def running(self, *, alerts: bool = False) -> Iterator[None]:
        stop = Event()
        workers = [Thread(target=self._drain, args=(stop, operation), name=name)
                   for name, operation in (("slack-dm-status", self.project_once), ("slack-review-effects", self.work_once))]
        if alerts:
            from .alerts import monitor
            workers.append(Thread(target=monitor, args=(stop, self._store, self._api), name="review-alerts"))
        for thread in workers:
            thread.start()
        try:
            yield
        finally:
            stop.set()
            for thread in workers:
                thread.join()

    @staticmethod
    def _drain(stop: Event, operation: Callable[[], object]) -> None:
        while not stop.is_set():
            try:
                operation()
            except sqlite3.Error:
                _LOG.warning("Slack 검토 흐름의 SQLite 상태를 읽거나 기록하지 못했습니다.")
            stop.wait(1)

    def work_once(self) -> bool:
        if self.assignments and self.assignments.work():
            return True
        if self._publisher is not None:
            decision = self._store.claim_decision()
            if decision:
                self._publish(decision)
                return True
        if self._allow_samples:
            for run in self._store.dms():
                if run.samples == "QUEUED" and self._store.claim_samples(run.run_id):
                    self._share(run.run_id)
                    return True
        return False

    def _publish(self, view: ReviewView) -> None:
        assert self._publisher is not None
        error = None
        try:
            if view.nonce is None or view.decision is None:
                raise PublishError("publish_stale")
            plan = self._publisher.preview(view.run_id, self._actor, nonce=view.nonce)
            if plan.revision != view.revision:
                raise PublishError("publish_stale")
            self._publisher.decide(plan, self._actor, view.decision)
        except PublishError as exc:
            error = _code(str(exc))
        self._store.finish_decision(view, code=error)

    def _share(self, run_id: str) -> None:
        run = self._store.get_dm(run_id)
        state, ids = "UNAVAILABLE", ()
        try:
            if not run or not run.channel or not run.message_ts or run.review_state != "WAITING":
                return
            revision, layout = self._speaker.layout(run_id)
            count = sum(bool(samples) for _, samples in layout)
            if revision != run.sample_revision or not 0 < count <= MAX_DM_CLIPS:
                return
            clips: list[Clip] = [(f"speaker-{index + 1:02d}.wav", f"화자 {index + 1} · 대표 음성",
                                  self._speaker.sample(run_id, samples[0]))
                                 for index, (_, samples) in enumerate(layout) if samples]
            ids = self._api.send_samples(run.channel, run.message_ts, clips)
            state = "VERIFIED"
        except ExtractionError:
            pass
        except DMShareError as error:
            state, ids = "UNVERIFIED", error.file_ids
        except SlackRequestError:
            state = "UNVERIFIED"
        finally:
            self._store.finish_samples(run_id, state, ids)

    def project_once(self) -> None:
        for run in self._store.dms():
            outcome = self._publisher.status(run.run_id) if self._publisher and run.review_state == "SUCCEEDED" else None
            text, blocks = self._render(run, outcome)
            key = sha256(json.dumps([text, blocks], ensure_ascii=False).encode("utf-8")).hexdigest()
            if run.delivery == "PENDING" and self._store.claim_dm(run.run_id):
                ts = None
                try:
                    channel = self._api.open_dm()
                    self._store.track_channel(run.run_id, channel)
                    ts = self._api.post_status(channel, text, blocks)
                except SlackRequestError:
                    _LOG.warning("Slack 상태 DM의 전송 여부를 확인하지 못했습니다. 재전송하지 않습니다.")
                self._store.finish_dm(run.run_id, key, ts)
            elif run.delivery == "ACTIVE" and run.channel and run.message_ts and key != run.last_render:
                if not self._store.claim_update(run.run_id, key, run.last_render):
                    continue
                try:
                    self._api.update_status(run.channel, run.message_ts, text, blocks)
                except SlackRequestError:
                    self._store.audit(run.run_id, "SLACK_DM_UPDATE_UNVERIFIED")
                else:
                    self._store.audit(run.run_id, "SLACK_DM_UPDATED")

    def _render(self, run: DMRun, outcome: PublishOutcome | None) -> tuple[str, Blocks]:
        actions: list[dict[str, object]] = []
        if outcome and outcome.state != "WAITING_APPROVAL":
            summary = {
                "EXECUTING": "Notion 승인 완료 · 등록 및 재조회 중. 오래 지속되면 같은 실행의 게시 기록을 확인하세요.",
                "SUCCEEDED": "Notion 등록·재조회 완료.",
                "REJECTED": "Notion 게시 거절 · 페이지를 만들지 않았습니다.",
                "FAILED": "Notion 게시 실패 · 대상 DB 권한과 이 실행의 감사 기록을 확인하세요.",
                "COMPENSATED": "Notion 게시 실패 · 이번 실행에 만든 페이지를 되돌리고 확인했습니다.",
                "MANUAL_REQUIRED": "Notion 반영 여부 확인 필요 · 다시 등록하지 말고 Automation Key와 감사 기록을 대조하세요.",
            }.get(outcome.state, "Notion 상태 확인 필요.")
            if outcome.error_code:
                summary += f" ({_code(outcome.error_code)})"
            if outcome.state == "SUCCEEDED" and outcome.meeting_url:
                actions.append({"type": "button", "action_id": "open_verified_notion", "text": plain("Notion 회의록 열기"),
                                "url": outcome.meeting_url})
        elif run.review_state == "SUCCEEDED":
            if run.decision_pending:
                summary = "Notion 게시 결정 기록 완료 · 처리 대기. 오래 지속되면 같은 실행의 승인 기록을 확인하세요."
            else:
                summary = f"수정본 {run.edit_version} 저장 완료." if run.edit_version else "로컬 초안 검증 완료."
                summary += " 저장은 게시 승인이 아닙니다." if self._publisher else " 외부 게시 꺼짐."
                actions.append(button(EDIT, "할 일 검토·수정", run.run_id))
                if self._drafts.pending_reason(run.run_id):
                    summary = "수정 요청 · 할 일 검토·수정에서 사유를 확인하고 변경 내용을 저장하세요. 게시 전 재승인이 필요합니다."
                elif self._publisher:
                    actions.append(button(OPEN_DRAFT, "Notion 게시 검토", run.run_id))
        elif run.review_state == "FAILED":
            summary = f"로컬 추출 실패 ({_code(run.review_error)}) · 이 실행의 로컬 초안·감사 기록을 확인하세요. 게시하지 않았습니다."
        elif run.review_state in ("QUEUED", "RUNNING"):
            summary = "로컬 초안 추출 대기." if run.review_state == "QUEUED" else "로컬 모델로 초안 추출 중."
        elif run.review_state == "WAITING":
            summary = "전사·화자 분리 완료 · 날짜와 화자 확인 대기."
            actions.append(button(OPEN_SPEAKERS, "화자 확인", run.run_id))
            if run.samples == "LOCAL_ONLY":
                summary += " 대표 음성은 로컬에만 있습니다."
                if self._allow_samples:
                    actions.append(button(SHARE_SAMPLES, "대표 음성 DM 공유", run.run_id))
        elif run.speech_state == "FAILED":
            summary = f"전사·화자 분리 실패 ({_code(run.speech_error)}) · 다시 올리기 전에 로컬 전사 감사 기록을 확인하세요."
        elif run.speech_state in ("QUEUED", "RUNNING"):
            summary = "전사·화자 분리 대기." if run.speech_state == "QUEUED" else "로컬 전사·화자 분리 중."
        elif run.copy_state == "MANUAL_REQUIRED":
            summary = "Drive 저장 결과 확인 필요 · 다시 올리지 말고 예약 파일과 감사 기록을 대조하세요."
        elif run.copy_state in ("QUEUED", "COPYING", "STORED") and (run.watch_expires or 0) <= time():
            summary = "Drive 구독 만료 · 같은 실행의 저장 상태와 구독을 확인하세요."
        else:
            summary = {"QUEUED": "접수 완료 · Drive 저장 대기.", "COPYING": "Drive 원본 저장 중.",
                       "STORED": "Drive 원본 저장 · 변경 확인 대기."}.get(run.copy_state, "Drive 원본 확인 완료.")
        if run.samples == "UNVERIFIED":
            summary += " 샘플 공유 결과를 확인하지 못했습니다. 다시 공유하지 말고 이 DM 스레드를 확인하세요."
        elif run.review_state == "WAITING":
            summary += {"VERIFIED": " 대표 음성은 이 DM 스레드에서 들을 수 있습니다.",
                        "UNAVAILABLE": " 공유할 수 있는 샘플이 없거나 한도를 넘었습니다. 로컬 검토를 이용하세요.",
                        "QUEUED": " 샘플 공유 대기.", "SENDING": " 샘플 공유 처리 중."}.get(run.samples, "")
        if run.notice == "publish_held":
            summary += " 게시 보류 중 · 다시 검토할 수 있습니다."
        elif run.notice:
            summary += f" ({_code(run.notice)}) " + _NEXT.get(run.notice, "검토 처리 확인 필요 · 이 실행의 로컬 기록을 확인하세요.")
        text = f"회의 접수 {run.run_id[:10]} · {summary}"
        blocks: Blocks = [section(text)]
        if actions:
            blocks.append({"type": "actions", "elements": actions})
        if outcome and outcome.state == "SUCCEEDED" and self.assignments:
            blocks.extend(self.assignments.dashboard(run.run_id))
        return text, blocks
