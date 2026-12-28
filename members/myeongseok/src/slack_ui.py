"""Slack 접수 메시지와 공통 회의정보 확인 입력창."""

from __future__ import annotations

import json
from typing import Any

from .audio_config import is_audio
from .slack_intake import MeetingDetails


def plain(text: str) -> dict[str, str]:
    return {"type": "plain_text", "text": text}


def receipt(row: dict[str, Any], filename: str) -> dict[str, Any]:
    # https://docs.slack.dev/reference/block-kit/blocks/actions-block/
    direct = row.get("file_id", "").startswith("drive:")
    return {
        "channel": row["channel"],
        "text": "Drive 전사본이 접수됐습니다. 관리자는 회의정보를 확인해 주세요."
        if direct
        else "전사본이 접수됐습니다. 업로더는 회의정보를 확인해 주세요.",
        "blocks": [
            {
                "type": "section",
                "text": plain(
                    ("음성 접수: " if is_audio(filename) else "전사본 접수: ") + filename[:200]
                ),
            },
            *(
                [
                    {
                        "type": "section",
                        "text": plain(
                            "500MB·3시간 이하 음성: 제출하면 Drive 원본 보관과 이 PC의 전사를 시작합니다. 전사 후 화자 이름을 사람이 확인하며 실제 업무 등록은 별도 승인합니다."
                        ),
                    }
                ]
                if is_audio(filename)
                else []
            ),
            {
                "type": "section",
                "text": plain(
                    "이미 Drive에 보관된 파일입니다. 관리자가 회의정보를 확인하고 분석 시작을 승인해 주세요."
                    if direct
                    else "업로더 또는 관리자가 회의정보를 확인하고 보관·분석 시작을 승인해 주세요."
                ),
            },
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "intake_info",
                        "text": plain("회의정보 확인"),
                        "value": json.dumps({"id": row["id"], "version": row["version"]}),
                    }
                ],
            },
        ],
    }


def meeting_modal(
    row: dict[str, Any], members: list[dict[str, Any]], project: str
) -> dict[str, Any]:
    # https://docs.slack.dev/surfaces/modals/
    # https://docs.slack.dev/reference/block-kit/block-elements/multi-select-menu-element/
    options = [
        {"text": plain((person["name"] + " · " + person["role"])[:75]), "value": person["user_id"]}
        for person in members
    ]
    approvers = [option for option, person in zip(options, members) if person["can_approve"]]
    if not options or not approvers:
        raise ValueError("프로젝트 명단과 승인자를 먼저 등록해 주세요.")

    def field(
        name: str, label: str, element: dict[str, Any], optional: bool = False
    ) -> dict[str, Any]:
        return {
            "type": "input",
            "block_id": name,
            "label": plain(label),
            "element": {"action_id": "value", **element},
            "optional": optional,
        }

    blocks = [
        {
            "type": "section",
            "text": plain("프로젝트: " + project + " / " + str(row["filename"] or "전사본")[:150]),
        },
        field("title", "회의 제목", {"type": "plain_text_input", "max_length": 150}),
        # 업로드 날짜를 회의 날짜로 추측하지 않습니다.
        field("date", "실제 회의 날짜", {"type": "datepicker"}),
        field("attendees", "실제 참석자", {"type": "multi_static_select", "options": options}),
        field(
            "decision_makers",
            "이번 회의의 결정권자 (실제 참석자 중)",
            {"type": "multi_static_select", "options": options},
            True,
        ),
        field(
            "candidates",
            "불참했지만 업무를 수행할 수 있는 사람",
            {"type": "multi_static_select", "options": options},
            True,
        ),
        field(
            "unlinked_candidates",
            "명단에 없는 수행 후보 이름 (계정 연결 전 배정 보류)",
            {"type": "plain_text_input", "multiline": True, "max_length": 2000},
            True,
        ),
        field("approver", "최종 업무 등록 승인자", {"type": "static_select", "options": approvers}),
        {
            "type": "section",
            "text": plain(
                "제출은 Drive 원본 보관·로컬 음성 전사·화자 확인 후 추출 시작에 대한 승인입니다. 업무 등록은 별도 승인합니다."
                if is_audio(row["filename"] or "")
                else "제출은 Drive 보관·분석 시작에 대한 승인입니다. 업무 등록은 추출 이후 별도로 승인합니다."
            ),
        },
    ]
    return {
        "type": "modal",
        "callback_id": "meeting_intake",
        "title": plain("회의정보 확인"),
        "submit": plain("보관·분석 시작"),
        "close": plain("취소"),
        "blocks": blocks,
    }


def read_details(values: dict[str, Any]) -> MeetingDetails:
    def element(name: str) -> dict[str, Any]:
        return values.get(name, {}).get("value", {})

    def selected(name: str) -> list[str]:
        return [option["value"] for option in element(name).get("selected_options") or []]

    return MeetingDetails(
        title=(element("title").get("value") or "").strip(),
        date=element("date").get("selected_date"),
        attendees=selected("attendees"),
        decision_makers=selected("decision_makers"),
        candidates=selected("candidates"),
        unlinked_candidates=element("unlinked_candidates").get("value") or "",
        approver=(element("approver").get("selected_option") or {}).get("value", ""),
    )


def accepted_modal() -> dict[str, Any]:
    return {
        "response_action": "update",
        "view": {
            "type": "modal",
            "title": plain("접수 승인 완료"),
            "close": plain("닫기"),
            "blocks": [
                {
                    "type": "section",
                    "text": plain(
                        "회의정보와 보관·분석 시작 승인을 저장했습니다. 연결이 준비되면 Drive 보관 후 AI로 추출하고 이 채널의 접수 스레드에 결과를 안내합니다. 업무 등록은 이후 별도 승인합니다."
                    ),
                }
            ],
        },
    }
