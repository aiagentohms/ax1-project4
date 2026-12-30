"""검증한 추출본 위에서 할 일만 수정한다. 근거와 회의 기록은 읽기 전용이다."""
from datetime import date
import json
from typing import Any

from shared.schemas.result import ActionItem, ResultFile

from ..integrations.slack import ACTION_ID
from ..integrations.slack_review import Blocks
from ..storage.notion_publish import DraftFiles, PublishError
from .slack_intake import _object, _value
from .slack_review_views import modal, plain, section

EDIT = "edit_actions"
EDIT_VIEW = "meeting_edit_actions"


class FieldError(ValueError):
    def __init__(self, block: str, message: str) -> None:
        super().__init__(message)
        self.block = block


def _load(draft: DraftFiles) -> tuple[ResultFile, list[str], date]:
    try:
        content = ResultFile.model_validate_json(draft.result)
        form = json.loads(draft.confirmation)
        names = sorted({name for name in form["mapping"].values() if name})
        return content, names, date.fromisoformat(form["date"])
    except (ValueError, TypeError, KeyError, AttributeError):
        raise PublishError("publish_draft_unverified") from None


def _input(key: str, label: str, kind: str, optional: bool = False, **attrs: Any) -> dict[str, object]:
    return {"type": "input", "block_id": key, "label": plain(label), "optional": optional,
            "element": {"type": kind, "action_id": ACTION_ID, **attrs}}


def edit_view(ticket: str, draft: DraftFiles, reason: str | None = None) -> dict[str, object]:
    # https://docs.slack.dev/surfaces/modals/ · https://docs.slack.dev/reference/block-kit/block-elements/
    content, names, meeting = _load(draft)
    if not content.action_items:
        raise PublishError("edit_empty")
    version = f"수정본 {draft.stamp.edit_version}" if draft.stamp.edit_version else "추출 원본"
    blocks: Blocks = [section(f"{meeting} · {version} · 할 일 {len(content.action_items)}건\n"
                              "저장해도 게시하거나 재추출하지 않습니다. 담당자를 비우면 확인 필요로 보류합니다."),
                      section("확인된 이름: " + (", ".join(names) or "없음"))]
    if reason:
        blocks.insert(0, section(f"수정 요청: {reason}\n변경 내용을 저장한 뒤 게시안을 다시 검토하세요."))
    options = [{"text": plain("확인 필요 · 보류"), "value": "hold"}, {"text": plain("확정"), "value": "ready"}]
    for i, item in enumerate(content.action_items):
        blocks.append({"type": "divider"})
        blocks.append(section(f"{i + 1}. 근거 발화\n{item.evidence}"))
        blocks.append(_input(f"task_{i}", "할 일", "plain_text_input", initial_value=item.task,
                             multiline=True, max_length=1800))
        blocks.append(_input(f"owner_{i}", "담당자 · 확인된 이름만 입력", "plain_text_input", True,
                             max_length=128, **({"initial_value": item.owner} if item.owner else {})))
        blocks.append(_input(f"due_{i}", "기한 · 미정이면 비움", "datepicker", True,
                             **({"initial_date": item.due.isoformat()} if item.due else {})))
        blocks.append(_input(f"status_{i}", "검토 상태", "radio_buttons", options=options,
                             initial_option=options[int(item.status == "확정")]))
    if (len(blocks) > 100 or any(len(item.task) > 1800 for item in content.action_items)
            or any(len(str(_object(block.get("text")).get("text", ""))) > 3000 for block in blocks)
            or len(json.dumps(blocks, ensure_ascii=False).encode()) > 90000):
        raise PublishError("edit_too_large")
    return modal(EDIT_VIEW, ticket, "할 일 검토·수정", "수정본 저장", blocks)


def parse_edits(draft: DraftFiles, values: dict[str, object]) -> ResultFile:
    content, names, meeting = _load(draft)
    if set(values) != {f"{k}_{i}" for i in range(len(content.action_items)) for k in ("task", "owner", "due", "status")}:
        raise FieldError("task_0", "입력 항목이 일치하지 않습니다. 다시 여세요.")
    for i, original in enumerate(content.action_items):
        task = _value(values, f"task_{i}", "plain_text_input").get("value")
        if not isinstance(task, str) or not task.strip() or len(task) > 1800 or not task.replace("\n", "").isprintable():
            raise FieldError(f"task_{i}", "할 일을 1~1800자로 작성하세요.")
        owner = _value(values, f"owner_{i}", "plain_text_input").get("value", False)
        if owner is not None and not isinstance(owner, str):
            raise FieldError(f"owner_{i}", "담당자 입력을 확인하세요.")
        owner = (owner or "").strip() or None
        if owner and owner not in names:
            raise FieldError(f"owner_{i}", "위의 확인된 이름을 입력하거나 비워 두세요.")
        raw = _value(values, f"due_{i}", "datepicker").get("selected_date", False)
        try:
            due = None if raw is None else date.fromisoformat(str(raw))
            if due and (due < meeting or raw != due.isoformat()):
                raise ValueError()
        except ValueError:
            raise FieldError(f"due_{i}", "회의 날짜 이후(당일 포함)를 선택하거나 비워 두세요.") from None
        choice = _object(_value(values, f"status_{i}", "radio_buttons").get("selected_option")).get("value")
        if choice not in ("hold", "ready"):
            raise FieldError(f"status_{i}", "검토 상태를 선택하세요.")
        content.action_items[i] = ActionItem(task=task.strip(), owner=owner, due=due, evidence=original.evidence,
                                             status="확정" if choice == "ready" and owner else "확인 필요")
    return content
