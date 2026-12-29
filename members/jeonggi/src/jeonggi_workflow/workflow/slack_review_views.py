"""검토용 Slack 상태 카드와 입력 폼. 발화 원문은 넣지 않는다."""
from ..integrations.slack import ACTION_ID
from ..integrations.slack_review import Blocks
from ..storage.notion_publish import PublishError
from .notion_publish import ApprovalPlan

SPEAKER_VIEW = "meeting_speaker_review"
NOTION_VIEW = "meeting_notion_approval"
OPEN_SPEAKERS = "review_speakers"
OPEN_DRAFT = "review_draft"
SHARE_SAMPLES = "review_share_samples"
REVIEW_DATE = "review_date"
REVIEW_TITLE = "review_title"
PUBLISH_DECISION = "publish_decision"
MAX_MODAL_SPEAKERS = 40


def plain(text: str) -> dict[str, str]:
    return {"type": "plain_text", "text": text}


def section(text: str) -> dict[str, object]:
    return {"type": "section", "text": plain(text)}


def button(action: str, label: str, run_id: str) -> dict[str, object]:
    element: dict[str, object] = {"type": "button", "action_id": action, "text": plain(label), "value": run_id}
    if action == "edit_actions":
        element["confirm"] = {
            "title": plain("Slack에서 초안을 열까요?"),
            "text": plain("할 일과 인용된 발화, 확인된 이름을 이 Slack 팝업에 표시합니다. DM 본문이나 채널에는 쓰지 않습니다."),
            "confirm": plain("검토하기"), "deny": plain("취소"),
        }
    if action == SHARE_SAMPLES:
        # https://docs.slack.dev/reference/block-kit/composition-objects/confirmation-dialog-object/
        element["confirm"] = {
            "title": plain("대표 음성을 Slack에 공유할까요?"),
            "text": plain("이 실행의 짧은 WAV를 앱과 나의 1:1 DM 스레드에만 올립니다. 파일은 Slack에 남고 워크스페이스 보존 정책이 적용됩니다. 거절해도 로컬에서 들을 수 있습니다."),
            "confirm": plain("이 DM에만 공유"), "deny": plain("공유 안 함"),
        }
    return element


def modal(kind: str, ticket: str, title: str, submit: str, blocks: Blocks) -> dict[str, object]:
    # https://docs.slack.dev/surfaces/modals/
    return {"type": "modal", "callback_id": kind, "private_metadata": ticket,
            "title": plain(title), "submit": plain(submit), "close": plain("닫기"), "blocks": blocks}


def speaker_view(ticket: str, layout: tuple[tuple[str, tuple[int, ...]], ...]) -> dict[str, object]:
    # https://docs.slack.dev/reference/block-kit/block-elements/date-picker-element/
    blocks: Blocks = [
        section("대표 음성을 공유했다면 이 앱의 DM 스레드에서 들을 수 있습니다. 모르는 화자는 비워 두세요. 이름 확인은 초안 생성만 시작하며 Notion 게시 승인이 아닙니다."),
        {"type": "input", "block_id": REVIEW_DATE, "label": plain("회의 날짜"),
         "element": {"type": "datepicker", "action_id": ACTION_ID}},
        {"type": "input", "block_id": REVIEW_TITLE, "label": plain("회의 제목"), "optional": True,
         "element": {"type": "plain_text_input", "action_id": ACTION_ID, "max_length": 256}},
    ]
    for index, (_, samples) in enumerate(layout):
        label = f"화자 {index + 1} 이름" + (" (샘플 없음)" if not samples else "")
        blocks.append({"type": "input", "block_id": f"speaker_{index}", "label": plain(label), "optional": True,
                       "element": {"type": "plain_text_input", "action_id": ACTION_ID, "max_length": 128}})
    return modal(SPEAKER_VIEW, ticket, "날짜·화자 확인", "로컬 초안 생성", blocks)


def notion_view(ticket: str, plan: ApprovalPlan) -> dict[str, object]:
    # https://docs.slack.dev/reference/block-kit/blocks/section-block/
    # https://docs.slack.dev/reference/block-kit/block-elements/radio-button-group-element/
    blocks: Blocks = [section(f"게시 대상: 비공개 Notion 테스트 데이터 소스 {plan.data_source_id}\n"
                      f"수정본 {plan.stamp.edit_version} · 검토 버전: {plan.revision[:12]}\n"
                      f"게시: 회의록 1건, 확정 업무 {len(plan.records) - 1}건 · 게시 제외: 업무 {plan.held}건\n"
                      "수정하려면 닫고 DM의 ‘할 일 검토·수정’을 누르세요. 아래에 표시한 범위만 등록합니다. 일부 등록 후 실패하면 이번 실행에서 등록·확인한 미변경 페이지만 되돌립니다.")]
    lines: list[str] = []
    for index, record in enumerate(plan.records):
        if index:
            lines.append("")
        lines.extend((record.title, *record.paragraphs))
        if index and not any(line.startswith("기한: ") for line in record.paragraphs):
            lines.append("기한 없음")
    joined = "\n".join(lines)
    if len(joined.encode("utf-16-le")) > 60_000:
        raise PublishError("slack_preview_too_large")
    # 원문을 자르는 대신 모든 게시 내용을 Block Kit 상한 아래의 여러 블록으로 나눈다.
    blocks.extend(section(joined[pos:pos + 1400]) for pos in range(0, len(joined), 1400))
    blocks.append({"type": "input", "block_id": "publish_reason", "optional": True,
                   "label": plain("사유 (수정 요청·처리 종료 시 필수)"),
                   "element": {"type": "plain_text_input", "action_id": ACTION_ID, "max_length": 500}})
    blocks.append({"type": "input", "block_id": PUBLISH_DECISION, "label": plain("이 버전의 게시 결정"),
                   "element": {"type": "radio_buttons", "action_id": ACTION_ID, "options": [
                       {"text": plain("이 내용으로 Notion 게시 승인"), "value": "approve"},
                       {"text": plain("수정 요청 · 할 일 수정 후 재검토"), "value": "revise"},
                       {"text": plain("게시 보류 · 나중에 다시 검토"), "value": "hold"},
                       {"text": plain("처리 종료 · 게시하지 않음 (재개 불가)"), "value": "reject"},
                   ]}})
    return modal(NOTION_VIEW, ticket, "Notion 게시 검토", "결정 제출", blocks)
