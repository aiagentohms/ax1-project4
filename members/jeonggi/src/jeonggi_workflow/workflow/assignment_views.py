"""업무별 관리자 승인과 수신자 전용 응답 화면."""
from ..integrations.slack import ACTION_ID
from .slack_review_views import button, modal, plain, section

CATEGORIES = ("담당자 오류", "기한 조정", "업무 범위 확인", "기타")
LABEL = {"WAIT": "응답 대기", "ACCEPT": "수락 완료", "REVIEW": "재검토 요청", "QUEUED": "발송 준비",
         "RUNNING": "처리 중 · 지연 시 기록 확인", "MANUAL": "처리 확인 필요", "NEW": "미배정",
         "ACCEPTING": "수락 처리 중", "REVIEWING": "재검토 처리 중"}


def field(key: str, label: str, kind: str, optional: bool = False, **attrs: object) -> dict:
    return {"type": "input", "block_id": key, "label": plain(label), "optional": optional,
            "element": {"action_id": ACTION_ID, "type": kind, **attrs}}


def editor(ticket: str, plan: dict, reason: str | None) -> dict:
    # https://docs.slack.dev/reference/block-kit/block-elements/select-menu-element/
    # https://docs.slack.dev/reference/block-kit/block-elements/checkboxes-element/
    blocks = [section(plan['title'])]
    if reason:
        blocks.append(section("재검토 요청 · " + reason))
    if plan['version']:
        blocks.append(section("이전 Slack 계정: " + plan['old_member'] + " · 승인 시 이전 배정은 취소됩니다."))
    blocks.extend([field("member", "DM을 받을 Slack 계정", "users_select"),
                   field("owner", "Notion 담당자 이름 · 위 계정과 대조하세요", "plain_text_input",
                         initial_value=plan['owner'], max_length=100),
                   field("due", "기한", "datepicker", not plan['event'],
                         **({"initial_date": plan['due']} if plan['due'] else {}))])
    if plan['event']:
        blocks.append(section("기존 종일 일정도 변경합니다."))
    elif plan['calendar']:
        blocks.append(field("schedule", "회의 업무 자동화", "checkboxes", True,
                            options=[{"text": plain("종일 일정 추가 · 초대 없음"), "value": "yes"}]))
    if plan['version']:
        blocks.append(field("note", "변경 또는 재확인 사유", "plain_text_input", max_length=300))
    return modal("job_edit", ticket, "업무 배정 검토", "미리보기", blocks)


def confirmation(ticket: str, plan: dict) -> dict:
    # https://docs.slack.dev/surfaces/modals/#updating_views
    schedule = "기존 일정 변경" if plan['event'] else "종일 일정 추가" if plan['calendar'] else "등록 안 함"
    blocks: list[dict[str, object]] = [section(plan['title']), section(f"Notion 담당자: {plan['owner']} · 기한: {plan['due'] or '미정'}"),
              {"type": "section", "text": {"type": "mrkdwn", "text": "배정 DM → <@" + plan['member'] + ">"}},
              section("회의 업무 자동화 · " + schedule)]
    if plan['version']:
        blocks.append(section("이전 DM을 취소하고 새 배정을 보냅니다. 사유: " + plan['note']))
    blocks.append(section("승인하면 이 업무만 반영하고 확인한 뒤 DM을 보냅니다. 발송 전 실패하면 이번 변경만 되돌립니다."))
    return modal("job_confirm", ticket, "배정 최종 확인", "배정 승인", blocks)


def review(ticket: str) -> dict:
    return modal("job_reason", ticket, "관리자에게 재검토 요청", "요청 보내기", [
        field("category", "유형", "static_select", options=[{"text": plain(x), "value": x} for x in CATEGORIES]),
        field("reason", "관리자에게만 전달할 사유", "plain_text_input", max_length=500)])


def message(plan: dict, url: str, token: str) -> list[dict]:
    accept = button("job_accept", "업무 수락", token)
    accept.update(style="primary", confirm={"title": plain("업무를 수락할까요?"),
                  "text": plain("관리자에게 수락 상태가 표시됩니다."), "confirm": plain("수락"), "deny": plain("취소")})
    return [section("새 업무가 배정됐습니다. · 수락 대기"), section(plan['title']),
            section("기한: " + (plan['due'] or "미정")), {"type": "actions", "elements": [accept,
            button("job_review", "재검토 요청", token), {"type": "button", "action_id": "job_url",
            "text": plain("Notion 업무 열기"), "url": url}]}]
