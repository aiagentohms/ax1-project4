"""검증된 초안의 선택 항목을 별도 승인한 뒤 동일 실행에서 Notion에 기록한다."""
from dataclasses import asdict, dataclass
from datetime import date
from hashlib import sha256
import json
import re
from pathlib import Path
import unicodedata
from uuid import uuid4

from shared.schemas.result import ResultFile

from ..integrations.notion import NotionClient, NotionError, NotionRecord, VerifiedPage
from ..storage.notion_publish import Decision, DraftFiles, DraftStamp, NotionPublishStore, PublishError, PublishOutcome

_MAX_TASKS = 20
_MAX_PARAGRAPHS = 80


@dataclass(frozen=True, slots=True)
class ApprovalPlan:
    run_id: str
    stamp: DraftStamp
    data_source_id: str
    records: tuple[NotionRecord, ...]
    held: int
    nonce: str

    @property
    def revision(self) -> str:
        content = json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        return sha256(content.encode("utf-8")).hexdigest()


def _line(value: str) -> str:
    line = " ".join(value.split())
    if (not line or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in line)
            or len(line.encode("utf-16-le")) > 3_600):
        raise PublishError("publish_text_not_supported")
    return line


def _plan(run_id: str, draft: DraftFiles, target: str, items: tuple[int, ...] | None, nonce: str) -> ApprovalPlan:
    try:
        result = ResultFile.model_validate_json(draft.result)
        confirmation = json.loads(draft.confirmation)
        evidence = json.loads(draft.evidence)
        meeting_date = date.fromisoformat(confirmation["date"]).isoformat()
        title = confirmation["title"].strip() or f"회의 {meeting_date}"
        confirmed_names = {value for value in confirmation["mapping"].values() if isinstance(value, str)}
        if (result.meeting_id != run_id or result.input_mode != "audio" or evidence["run_id"] != run_id
                or evidence["attempt_id"] != draft.stamp.attempt_id or evidence["trial"] != result.run.trial):
            raise ValueError()
        refs: dict[tuple[str, int], tuple[str, ...]] = {}
        for item in evidence["items"]:
            ref = (item["group"], item["index"])
            turns = tuple(turn["turn_id"] for turn in item["turns"])
            if (ref in refs or not 1 <= len(turns) <= 10 or len(set(turns)) != len(turns)
                    or any(not re.fullmatch(r"U[0-9]{1,9}", turn) for turn in turns)):
                raise ValueError()
            refs[ref] = turns
        expected = {(group, index) for group, entries in (("action_items", result.action_items),
                    ("decisions", result.decisions), ("open_items", result.open_items)) for index in range(len(entries))}
        if set(refs) != expected:
            raise ValueError()
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
        raise PublishError("publish_draft_unverified") from None

    eligible = {index for index, item in enumerate(result.action_items, 1)
                if item.status == "확정" and item.owner in confirmed_names}
    if items is None:
        items = tuple(sorted(eligible))
    elif any(type(index) is not int or index not in eligible for index in items) or len(items) != len(set(items)):
        raise PublishError("publish_item_not_eligible")
    if len(items) > _MAX_TASKS or len(result.decisions) + len(result.open_items) + 2 > _MAX_PARAGRAPHS:
        raise PublishError("publish_plan_too_large")

    # 실제 발화 인용은 남기지 않는다. 로컬 초안으로 돌아갈 수 있도록 ID만 기록한다.
    meeting_blocks = [f"회의 날짜: {meeting_date}", f"회의 실행: {run_id}"]
    for group, prefix, entries in (("decisions", "결정", result.decisions), ("open_items", "미결", result.open_items)):
        meeting_blocks.extend(_line(f"{prefix}: {item.text} (근거 발화: {', '.join(refs[group, i])})")
                              for i, item in enumerate(entries))
    records = [NotionRecord(f"jp1:{run_id}:0", _line(f"[회의록] {title}"), tuple(meeting_blocks))]
    seen: set[tuple[str, str, date | None]] = set()
    for index in sorted(items):
        item = result.action_items[index - 1]
        task, owner = _line(item.task), _line(item.owner or "")
        key = (task, owner, item.due)
        if key in seen:
            raise PublishError("publish_duplicate_tasks")
        seen.add(key)
        due = (f"기한: {item.due.isoformat()}",) if item.due else ()
        records.append(NotionRecord(f"jp1:{run_id}:{index}", _line(f"[업무] {task}"),
                                    (_line(f"담당: {owner}"), *due, f"회의 실행: {run_id}",
                                     f"근거 발화: {', '.join(refs['action_items', index - 1])}")))
    return ApprovalPlan(run_id, draft.stamp, target, tuple(records), len(result.action_items) - len(items), nonce)


class NotionPublisher:
    def __init__(self, runtime: Path, client: NotionClient, approver: str) -> None:
        self.client, self.approver = client, approver
        self.store = NotionPublishStore(runtime)

    def _authorize(self, actor: str) -> None:
        # 호출자는 로컬 OS 계정 또는 서명이 검증된 Slack의 고정 주체를 전달한다.
        if not actor or not self.approver or actor != self.approver:
            raise PublishError("publish_approver_mismatch")

    def prepare(self, run_id: str, actor: str, *, items: tuple[int, ...] | None = None) -> ApprovalPlan:
        plan = self.preview(run_id, actor, items=items)
        self.stage(plan, actor)
        return plan

    def preview(self, run_id: str, actor: str, *, items: tuple[int, ...] | None = None,
                nonce: str | None = None) -> ApprovalPlan:
        self._authorize(actor)
        return _plan(run_id, self.store.draft(run_id), self.client.data_source_id, items, nonce or uuid4().hex)

    def stage(self, plan: ApprovalPlan, actor: str) -> None:
        self._authorize(actor)
        if plan.data_source_id != self.client.data_source_id:
            raise PublishError("publish_stale")
        self.store.stage(plan.run_id, plan.stamp, plan.revision, plan.data_source_id, tuple(record.key for record in plan.records))

    def status(self, run_id: str) -> PublishOutcome | None:
        return self.store.status(run_id)

    def decide(self, plan: ApprovalPlan, actor: str, decision: Decision) -> PublishOutcome:
        self._authorize(actor)
        if decision not in ("approve", "reject") or plan.data_source_id != self.client.data_source_id:
            raise PublishError("publish_stale")
        revision = plan.revision
        state, claimed = self.store.decide(plan.run_id, plan.stamp, revision, plan.data_source_id, actor, decision)
        if not claimed:
            return state
        return self._publish(plan, revision)

    def _publish(self, plan: ApprovalPlan, revision: str) -> PublishOutcome:
        def event(name: str, record: NotionRecord, *, page_id: str | None = None, error: str | None = None) -> None:
            self.store.record(plan.run_id, revision, name, effect_key=record.key, page_id=page_id, error_code=error)

        created: list[tuple[NotionRecord, VerifiedPage]] = []
        title_field = ""
        try:
            title_field = self.client.check()
            # 승인 범위 전부를 먼저 조회한다. 이전 이력과 관계없는 기존 페이지는 덮거나 지우지 않는다.
            for record in plan.records:
                existing = self.client.find(record.key)
                if existing:
                    event("NOTION_KEY_ALREADY_PRESENT", record, page_id=existing[0] if len(existing) == 1 else None)
                    raise NotionError("notion_key_exists", uncertain=True)
            for record in plan.records:
                event("NOTION_CREATE_STARTED", record)
                try:
                    page_id = self.client.create(record, title_field)
                    reconciled = False
                except NotionError as error:
                    event("NOTION_CREATE_ERROR", record, error=error.code)
                    if not error.uncertain:
                        raise
                    # POST는 다시 보내지 않는다. 승인한 키 하나가 확인될 때만 재조회한다.
                    try:
                        matches = self.client.find(record.key)
                    except NotionError:
                        matches = ()
                    if len(matches) != 1:
                        event("NOTION_OUTCOME_UNKNOWN", record, error=error.code)
                        raise
                    (page_id,) = matches
                    reconciled = True
                event("NOTION_PAGE_OBSERVED" if reconciled else "NOTION_CREATED", record, page_id=page_id)
                try:
                    verified = self.client.verify(page_id, record, title_field)
                except NotionError as error:
                    event("NOTION_READBACK_FAILED", record, page_id=page_id, error=error.code)
                    raise NotionError(error.code, uncertain=True) from None
                created.append((record, verified))
                event("NOTION_VERIFIED", record, page_id=page_id)
        except NotionError as error:
            manual = error.uncertain
            for record, verified in reversed(created):
                event("NOTION_COMPENSATION_STARTED", record, page_id=verified.page_id)
                try:
                    self.client.compensate(verified, record, title_field)
                except NotionError as rollback:
                    manual = True
                    event("NOTION_COMPENSATION_FAILED", record, page_id=verified.page_id, error=rollback.code)
                else:
                    event("NOTION_COMPENSATED", record, page_id=verified.page_id)
            outcome = PublishOutcome("MANUAL_REQUIRED" if manual else "COMPENSATED" if created else "FAILED", None, error.code)
        else:
            meeting = created[0][1]
            outcome = PublishOutcome("SUCCEEDED", meeting.page_id, None, meeting.page_url)
        return self.store.finish(plan.run_id, revision, outcome)
