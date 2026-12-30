"""본인 DM에서 수행자·승인자 역할을 시험하는 업무 후속 관리 화면."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from starlette.concurrency import run_in_threadpool

from .followup_store import Followups
from .review_ui import field
from .slack_ui import plain

STATES = {
    "REGISTERED": "등록됨",
    "ACKNOWLEDGED": "수행 확인",
    "UNDER_REVIEW": "검토 중",
    "COMPLETED": "완료",
    "CANCELLED": "취소",
}


def board(jobs: Followups, approval: str, actor: str, page: int = 0) -> dict[str, Any]:
    tasks = jobs.tasks(approval, None, actor)
    if page < 0 or page > max(0, (len(tasks) - 1) // 8):
        raise ValueError("없는 업무 페이지입니다.")
    blocks = [
        {
            "type": "section",
            "text": plain(
                "본인 전용 시험입니다. 실제 수행자에게는 알림이 가지 않습니다. 확인·이의를 시험하고 승인자 권한으로 변경·취소할 수 있습니다."
            ),
        }
    ]
    for task in tasks[page * 8 : (page + 1) * 8]:
        item = task["item"]
        blocks.append(
            {
                "type": "section",
                "text": plain(
                    item["text"]
                    + "\n담당: "
                    + (item.get("owner_name") or "미정")
                    + " / 기한: "
                    + (item.get("due") or "미정")
                    + " / "
                    + STATES[task["state"]]
                    + (" · 반영 중/수동 확인 필요" if task["busy"] else "")
                ),
            }
        )
        if not task["busy"] and task["state"] not in {"COMPLETED", "CANCELLED"}:
            blocks.append(
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "action_id": "task_edit",
                            "text": plain("확인·이의·변경"),
                            "value": json.dumps({"id": task["id"], "version": task["version"]}),
                        }
                    ],
                }
            )
    for next_page, label in ((page - 1, "이전 페이지"), (page + 1, "다음 페이지")):
        if 0 <= next_page < (len(tasks) + 7) // 8:
            blocks.append(
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "action_id": "task_board",
                            "text": plain(label),
                            "value": json.dumps({"approval": approval, "page": next_page}),
                        }
                    ],
                }
            )
    return {
        "type": "modal",
        "callback_id": "task_board",
        "title": plain("업무 후속 관리"),
        "close": plain("닫기"),
        "blocks": blocks,
    }


def form(jobs: Followups, task: dict[str, Any], nonce: str, actor: str) -> dict[str, Any]:
    options = (
        []
        if task["state"] == "UNDER_REVIEW"
        else [("ack", "업무 확인"), ("object", "이의 제기"), ("complete", "업무 완료")]
    )
    if task["state"] == "UNDER_REVIEW":
        options.append(("object", "이의 내용 보완"))
    if jobs.reviews.is_approver(task["intake"], actor):
        if task["state"] == "UNDER_REVIEW":
            options.append(("keep", "승인자: 기존 업무 유지"))
        options.extend([("change", "승인자: 내용·담당·기한 변경"), ("cancel", "승인자: 업무 취소")])
    item = task["item"]
    roster = jobs.reviews.jobs.archives.intakes.members()
    owners = [{"text": plain(person["name"]), "value": person["user_id"]} for person in roster]
    initial = next((option for option in owners if option["value"] == item["owner"]), None)
    return {
        "type": "modal",
        "callback_id": "task_submit",
        "private_metadata": nonce,
        "title": plain("업무 후속 처리"),
        "submit": plain("확인·처리 승인"),
        "close": plain("닫기"),
        "blocks": [
            {
                "type": "section",
                "text": plain(
                    "선택한 처리는 실제 테스트 DB·캘린더에 반영됩니다. 이의 제기는 기존 담당자·기한을 유지하고 검토 중으로 표시합니다. 아래 수정값은 승인자의 변경 선택에만 적용됩니다."
                ),
            },
            field(
                "choice",
                "처리 선택",
                {
                    "type": "static_select",
                    "options": [{"text": plain(label), "value": value} for value, label in options],
                },
            ),
            field(
                "reason",
                "이의·변경·취소 이유",
                {"type": "plain_text_input", "multiline": True, "max_length": 500},
                True,
            ),
            field(
                "text",
                "변경할 업무 내용",
                {
                    "type": "plain_text_input",
                    "multiline": True,
                    "max_length": 1000,
                    "initial_value": item["text"],
                },
            ),
            field(
                "owner",
                "변경할 담당자",
                {
                    "type": "static_select",
                    "options": owners,
                    **({"initial_option": initial} if initial else {}),
                },
            ),
            field(
                "due",
                "변경할 기한 (없으면 선택 해제)",
                {
                    "type": "datepicker",
                    **({"initial_date": item["due"]} if item.get("due") else {}),
                },
                True,
            ),
        ],
    }


async def handle(
    jobs: Followups, slack: Any, payload: dict[str, Any], actor: str
) -> dict[str, Any] | None:
    if payload.get("type") == "block_actions":
        action = payload["actions"][0]
        if action.get("action_id") not in {"task_board", "task_edit"}:
            return None
        if actor != jobs.admin:
            raise PermissionError("본인 테스트만 허용합니다.")
        if payload.get("view"):
            if payload["view"].get("callback_id") != "task_board":
                raise PermissionError("허용된 후속 관리 화면이 아닙니다.")
        elif not payload.get("channel", {}).get("id", "").startswith("D"):
            raise PermissionError("본인 DM에서만 시작할 수 있습니다.")
        value = json.loads(action["value"])
        nonce = None
        if action["action_id"] == "task_board":
            view = await run_in_threadpool(
                board, jobs, value["approval"], actor, int(value.get("page", 0))
            )
        else:
            nonce, task = await run_in_threadpool(
                jobs.open_form, value["id"], actor, int(value["version"])
            )
            view = form(jobs, task, nonce, actor)
        if payload.get("view"):
            identity = payload["view"]["id"]
            await asyncio.wait_for(
                slack.call(
                    "views.update", view_id=identity, hash=payload["view"]["hash"], view=view
                ),
                1.5,
            )
        else:
            result = await asyncio.wait_for(
                slack.call("views.open", trigger_id=payload["trigger_id"], view=view), 1.5
            )
            identity = result["view"]["id"]
        if nonce:
            await run_in_threadpool(jobs.bind, nonce, identity, actor)
        return {"ok": True}
    if (
        payload.get("type") == "view_submission"
        and payload["view"].get("callback_id") == "task_submit"
    ):
        view = payload["view"]
        values = view["state"]["values"]

        def val(name: str) -> dict[str, Any]:
            return values.get(name, {}).get("value", {})

        try:
            await run_in_threadpool(
                jobs.submit,
                view["private_metadata"],
                view["id"],
                actor,
                (val("choice").get("selected_option") or {}).get("value"),
                val("reason").get("value") or "",
                val("text").get("value"),
                (val("owner").get("selected_option") or {}).get("value"),
                val("due").get("selected_date"),
            )
        except ValueError:
            return {
                "response_action": "errors",
                "errors": {"choice": "이유·담당자·기한·최신 화면 여부를 확인해 주세요."},
            }
        return {
            "response_action": "update",
            "view": {
                "type": "modal",
                "title": plain("후속 처리 접수"),
                "close": plain("닫기"),
                "blocks": [
                    {
                        "type": "section",
                        "text": plain(
                            "요청을 저장했습니다. 처리 결과는 본인 테스트 DM으로 안내합니다."
                        ),
                    }
                ],
            },
        }
    return None
