"""항목 임시 저장과 최종 승인 확인을 구분하는 Slack 입력창."""

from __future__ import annotations

from typing import Any

from .review_store import ItemEdit
from .slack_ui import plain

LABELS = {"PENDING": "미검토", "REGISTER": "등록 대상", "HOLD": "보류", "EXCLUDE": "제외"}


def field(name: str, label: str, element: dict[str, Any], optional: bool = False) -> dict[str, Any]:
    return {
        "type": "input",
        "block_id": name,
        "label": plain(label),
        "element": {"action_id": "value", **element},
        "optional": optional,
    }


def item_modal(snapshot: dict[str, Any], position: int, nonce: str) -> dict[str, Any]:
    item = next(item for item in snapshot["items"] if item["position"] == position)
    edited = item["edited"]
    options = [
        {"text": plain(LABELS[value]), "value": value} for value in ("REGISTER", "HOLD", "EXCLUDE")
    ]
    choice: dict[str, Any] = {"type": "static_select", "options": options}
    if item["disposition"] != "PENDING":
        choice["initial_option"] = next(
            option for option in options if option["value"] == item["disposition"]
        )
    blocks = [
        {
            "type": "section",
            "text": plain("임시 저장입니다. 항목별 선택을 마친 뒤 최종 승인해야 합니다."),
        },
        field(
            "text",
            "항목 내용",
            {
                "type": "plain_text_input",
                "multiline": True,
                "max_length": 1000,
                "initial_value": edited["text"],
            },
        ),
        {"type": "section", "text": plain("AI 원본 근거: " + item["original"]["evidence"])},
    ]
    if item["kind"] == "action_items":
        owners = [
            {"text": plain((p["name"] + " · " + p["role"])[:75]), "value": p["user_id"]}
            for p in snapshot["roster"]
        ]
        initial = next((o for o in owners if o["value"] == edited["owner"]), None)
        owner_element = {
            "type": "static_select",
            "options": owners,
            "placeholder": plain("미정이면 비워 두세요"),
            **({"initial_option": initial} if initial else {}),
        }
        blocks.append(
            field("owner", "담당자 (미정은 선택 해제, 불참자도 배정 가능)", owner_element, True)
        )
        picker: dict[str, Any] = {"type": "datepicker"}
        if edited["due"]:
            picker["initial_date"] = edited["due"]
        blocks.append(field("due", "마감일 (기한이 없으면 비워 두세요)", picker, True))
    blocks.extend(
        [
            field("disposition", "처리 선택", choice),
            field(
                "reason",
                "수정·보류·제외 이유 (선택)",
                {
                    "type": "plain_text_input",
                    "multiline": True,
                    "max_length": 500,
                    **({"initial_value": edited["reason"]} if edited["reason"] else {}),
                },
                True,
            ),
        ]
    )
    return {
        "type": "modal",
        "callback_id": "review_item",
        "private_metadata": nonce,
        "title": plain("항목 수정·처리"),
        "submit": plain("임시 저장"),
        "close": plain("닫기"),
        "blocks": blocks,
    }


def final_modal(snapshot: dict[str, Any], nonce: str) -> dict[str, Any]:
    counts = {key: sum(item["disposition"] == key for item in snapshot["items"]) for key in LABELS}
    registering = bool(snapshot.get("registration_target"))
    choices = [
        {
            "text": plain(
                "선택한 내용의 최종 승인·외부 등록에 동의합니다"
                if registering
                else "선택한 내용으로 최종 승인합니다"
            ),
            "value": "approve",
        }
    ]
    choices.append(
        {"text": plain("전체 등록을 거절합니다 (외부 업무 등록 없음)"), "value": "reject"}
    )
    explanation = (
        "승인하면 등록 대상만 Dispatch 테스트 Notion DB와 전용 팀 캘린더에 반영합니다. 기한 없는 업무·결정·미결은 Notion에만 보관합니다. 중간 실패 시 이번 실행 내용을 복구합니다. 보류·제외 항목은 등록하지 않습니다."
        if registering
        else "승인하면 지금까지 저장한 수정·배정·처리 선택을 확정합니다. 보류·제외 항목은 등록 대상에 포함되지 않습니다.\n현재는 승인 기록만 저장하며 Notion·Calendar 등록은 아직 연결되지 않았습니다."
    )
    return {
        "type": "modal",
        "callback_id": "review_final",
        "private_metadata": nonce,
        "title": plain("최종 승인 확인"),
        "submit": plain("최종 승인·등록" if registering else "최종 승인"),
        "close": plain("닫기"),
        "blocks": [
            {
                "type": "section",
                "text": plain(
                    f"등록 대상 {counts['REGISTER']}개 · 보류 {counts['HOLD']}개 · 제외 {counts['EXCLUDE']}개"
                ),
            },
            {"type": "section", "text": plain(explanation)},
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "review_back",
                        "text": plain("검토 목록으로 돌아가기"),
                        "value": nonce,
                    }
                ],
            },
            field("confirm", "최종 확인", {"type": "static_select", "options": choices}),
        ],
    }


def read_edit(values: dict[str, Any]) -> ItemEdit:
    def value(name: str) -> dict[str, Any]:
        return values.get(name, {}).get("value", {})

    owner = (value("owner").get("selected_option") or {}).get("value")
    return ItemEdit(
        text=value("text").get("value") or "",
        disposition=(value("disposition").get("selected_option") or {}).get("value"),
        owner=None if owner == "__none__" else owner,
        due=value("due").get("selected_date"),
        reason=value("reason").get("value") or "",
    )


def queued_modal(registering: bool = False) -> dict[str, Any]:
    return {
        "type": "modal",
        "title": plain("최종 승인 접수"),
        "close": plain("닫기"),
        "blocks": [
            {
                "type": "section",
                "text": plain(
                    "최종 승인·등록 요청을 저장했습니다. 승인 처리 후 Notion·Calendar 반영 결과를 이 접수 스레드로 안내합니다."
                    if registering
                    else "최종 승인 요청을 저장했습니다. 영속 승인 처리 후 이 접수 스레드에 완료를 안내합니다. Notion·Calendar 업무 등록은 아직 실행하지 않습니다."
                ),
            }
        ],
    }
