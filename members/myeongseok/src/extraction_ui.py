"""AI 원본과 사람 검토 선택을 보여 주는 Slack 결과 화면."""

from __future__ import annotations

import json
from typing import Any

from .review_ui import LABELS
from .slack_ui import plain

PAGE_SIZE = 8


def result_button(intake: str, page: int, label: str = "추출 결과 보기") -> dict[str, Any]:
    return {
        "type": "button",
        "action_id": "extraction_view",
        "text": plain(label),
        "value": json.dumps({"id": intake, "page": page}),
    }


def result_notice(job: dict[str, Any], channel: str, thread: str) -> dict[str, Any]:
    if job["status"] != "WAITING_REVIEW":
        reason = {
            "EvidenceMismatchError": "AI 근거 인용이 전사본 원문과 일치하지 않아 중단했습니다.",
            "EvidenceReferenceError": "AI가 선택한 근거 구간을 확인할 수 없어 중단했습니다.",
            "BudgetExceeded": "설정된 추출 예산 한도에 도달해 중단했습니다.",
        }.get(
            job.get("last_error"),
            "AI 추출을 중단했습니다. 관리자가 예산·입력·실행 상태를 확인해 주세요.",
        )
        text = (
            reason + " 자동 재호출하지 않습니다. "
            "Drive 원본은 보존했으며 업무는 등록하지 않았습니다."
        )
        return {"channel": channel, "thread_ts": thread, "text": text}
    result = json.loads(job["result"])
    extraction = result["extraction"]
    text = (
        f"AI 추출 완료: 할 일 {len(extraction['action_items'])}개 · 결정 {len(extraction['decisions'])}개 "
        f"· 미결 {len(extraction['open_items'])}개. 사람 검토 대기 중이며 업무는 등록하지 않았습니다."
    )
    return {
        "channel": channel,
        "thread_ts": thread,
        "text": text,
        "blocks": [
            {"type": "section", "text": plain(text)},
            {"type": "actions", "elements": [result_button(job["intake"], 0)]},
        ],
    }


def result_modal(
    job: dict[str, Any], page: int = 0, review: dict[str, Any] | None = None
) -> dict[str, Any]:
    # https://docs.slack.dev/surfaces/modals/
    # https://docs.slack.dev/reference/block-kit/composition-objects/text-object/
    result = json.loads(job["result"])
    extraction = result["extraction"]
    items = [("할 일", item) for item in extraction["action_items"]]
    items += [("결정", item) for item in extraction["decisions"]]
    items += [("미결", item) for item in extraction["open_items"]]
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    if not 0 <= page < pages:
        raise ValueError("결과 페이지가 없습니다.")
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": plain(result["meeting"]["title"])},
        {
            "type": "section",
            "text": plain(
                f"{page + 1}/{pages} 페이지\nAI 초안과 사람의 검토 내용입니다. 외부 반영 상태는 아래 처리 상태를 확인해 주세요."
            ),
        },
    ]
    if review is not None:
        states = {
            "REVIEWING": "항목별 검토 중",
            "APPROVAL_QUEUED": "최종 승인 처리 중",
            "APPROVED": "최종 승인 완료 · 외부 등록 연결 대기",
            "APPROVAL_FAILED": "승인 처리 확인 필요",
        }
        states["REJECTED"] = "전체 등록 거절 · 업무 등록 없음"
        if review.get("execution_status"):
            states["APPROVED"] = "최종 승인 완료 · 외부 처리 상태: " + review["execution_status"]
        counts = " · ".join(
            f"{label} {sum(i['disposition'] == key for i in review['items'])}개"
            for key, label in LABELS.items()
        )
        blocks.append({"type": "section", "text": plain(states[review["status"]] + "\n" + counts)})
        if review["status"] == "REVIEWING":
            blocks.append(
                {
                    "type": "section",
                    "text": plain(
                        "기본 선택은 등록 대상입니다. 내용을 확인하고 변경할 항목만 수정·보류·제외하세요. 마지막에 최종 승인·등록을 눌러야 외부 서비스에 반영됩니다."
                    ),
                }
            )
    for offset, (kind, item) in enumerate(
        items[page * PAGE_SIZE : (page + 1) * PAGE_SIZE], page * PAGE_SIZE + 1
    ):
        label = item.get("task", item.get("text", ""))
        text = f"{offset}. [{kind}] {label}"
        if kind == "할 일":
            text += f"\n담당: {item['owner'] or '미정'} / 기한: {item['due'] or '미정'} / {item['status']}"
        selected = review["items"][offset - 1] if review is not None else None
        if selected is not None:
            edited = selected["edited"]
            text = f"{offset}. [{kind}] {edited['text']}\n처리: {LABELS[selected['disposition']]}"
            if selected.get("locked"):
                text += " · 이전 승인에서 등록 완료 (재등록 제외)"
            if kind == "할 일":
                text += f"\n담당: {edited['owner_name'] or '미정'} / 기한: {edited['due'] or '미정'} / {item['status']}"
            if edited["reason"]:
                text += "\n검토 이유: " + edited["reason"]
        blocks.extend(
            [
                {"type": "section", "text": plain(text)},
                {"type": "section", "text": plain("근거: " + item["evidence"])},
            ]
        )
        if (
            review is not None
            and review["can_edit"]
            and review["status"] == "REVIEWING"
            and not selected.get("locked")
        ):
            blocks.append(
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "action_id": "review_edit",
                            "text": plain(f"{offset}번 수정·처리"),
                            "value": json.dumps(
                                {
                                    "id": job["intake"],
                                    "version": review["version"],
                                    "position": offset - 1,
                                }
                            ),
                        }
                    ],
                }
            )
    if not items:
        blocks.append(
            {"type": "section", "text": plain("이 전사본에서 추출한 할 일·결정·미결이 없습니다.")}
        )
    buttons = []
    if page:
        buttons.append(result_button(job["intake"], page - 1, "이전 페이지"))
    if page + 1 < pages:
        buttons.append(result_button(job["intake"], page + 1, "다음 페이지"))
    # 같은 블록 안의 action_id는 고유해야 합니다. 중간 페이지에서는
    # 이전·다음 버튼을 별도 블록에 두어 같은 라우팅 ID를 유지합니다.
    # https://docs.slack.dev/reference/block-kit/block-elements/button-element/
    for button in buttons:
        blocks.append({"type": "actions", "elements": [button]})
    if review is not None and review["can_edit"] and review["status"] == "REVIEWING":
        if not any(i["disposition"] == "PENDING" for i in review["items"]):
            blocks.append(
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "action_id": "review_final",
                            "text": plain("최종 승인 검토"),
                            "value": json.dumps(
                                {"id": job["intake"], "version": review["version"]}
                            ),
                        }
                    ],
                }
            )
    if review is not None and review.get("can_admin") and review["status"] == "REVIEWING":
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "review_reassign",
                        "text": plain("관리자: 승인자 교체"),
                        "value": json.dumps({"id": job["intake"], "version": review["version"]}),
                    }
                ],
            }
        )
    if (
        review is not None
        and review["can_edit"]
        and review["status"] == "APPROVED"
        and review.get("execution_status") == "SUCCEEDED"
        and any(item["disposition"] == "HOLD" for item in review["items"])
    ):
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "review_reopen",
                        "text": plain("보류 항목 재심사"),
                        "value": json.dumps({"id": job["intake"], "version": review["version"]}),
                    }
                ],
            }
        )
    return {
        "type": "modal",
        "callback_id": "extraction_result",
        "title": plain("AI 추출 결과"),
        "close": plain("닫기"),
        "blocks": blocks,
    }
