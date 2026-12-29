"""음성 화자 번호를 사람이 실제 참석자에 연결하는 입력창."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from starlette.concurrency import run_in_threadpool

from .audio_previews import listing, url
from .slack_ui import plain


def mapping_modal(jobs: Any, intake: str, actor: str) -> dict[str, Any]:
    row, job = jobs.can_map(intake, actor)
    rows = json.loads(job["result"])
    samples = {s["speaker"]: s for s in listing(jobs, intake)}
    attendees = set(json.loads(row["details"])["attendees"])
    options = [{"text": plain("이름 미확인"), "value": "unknown"}] + [
        {"text": plain(member["name"]), "value": member["user_id"]}
        for member in jobs.intakes.members()
        if member["user_id"] in attendees
    ]
    blocks = [
        {
            "type": "section",
            "text": plain(
                "자동 화자 구분은 틀릴 수 있습니다. 발언 예시로 이름을 확인하세요. 알 수 없으면 이름 미확인으로 두며 담당자를 추측하지 않습니다. 제출하면 전사본을 Drive에 저장하고 AI 추출을 시작합니다. 업무 등록은 별도 승인합니다."
            ),
        }
    ]
    for speaker in sorted({item["speaker"] for item in rows}):
        examples = [item for item in rows if item["speaker"] == speaker][:2]
        blocks.append(
            {
                "type": "section",
                "text": plain(
                    "화자 "
                    + str(speaker + 1)
                    + " 발언 예시\n"
                    + "\n".join(f"{item['start']:.1f}초: {item['text'][:400]}" for item in examples)
                ),
            }
        )
        sample = samples.get(speaker)
        if sample and sample["status"] == "DONE":
            blocks.append(
                {
                    "type": "section",
                    "text": plain(
                        f"샘플 {sample['start']:.1f}~{sample['end']:.1f}초. 아래 발언의 일부입니다.\n{sample['excerpt']}"
                    ),
                    "accessory": {
                        "type": "button",
                        "action_id": f"audio_preview_{speaker}",
                        "text": plain("음성 듣기"),
                        "url": url(sample),
                    },
                }
            )
        else:
            blocks.append(
                {
                    "type": "context",
                    "elements": [
                        plain(
                            "음성 샘플 준비 중입니다. 나중에 화면을 다시 열거나 텍스트로 확인하세요."
                            if not sample or sample["status"] != "FAILED"
                            else "샘플을 만들지 못했습니다. 위 텍스트로 확인하거나 이름 미확인을 선택하세요."
                        )
                    ],
                }
            )
        blocks.append(
            {
                "type": "input",
                "block_id": "speaker_" + str(speaker),
                "label": plain("화자 " + str(speaker + 1) + " 이름"),
                "element": {
                    "type": "static_select",
                    "action_id": "value",
                    "options": options,
                    "initial_option": options[0],
                },
            }
        )
    return {
        "type": "modal",
        "callback_id": "audio_mapping",
        "title": plain("음성 화자 확인"),
        "private_metadata": jobs.open_form(intake, actor),
        "submit": plain("화자 확인·추출"),
        "close": plain("나중에"),
        "blocks": blocks,
    }


async def handle_audio(
    jobs: Any, slack: Any, payload: dict[str, Any], actor: str
) -> dict[str, Any] | None:
    if (
        payload.get("type") == "block_actions"
        and payload["actions"][0].get("action_id") == "audio_speakers"
    ):
        if payload.get("channel", {}).get("id") != jobs.intakes.settings.channel:
            raise PermissionError("허용되지 않은 화자 확인 채널")
        intake = payload["actions"][0]["value"]
        view = await run_in_threadpool(mapping_modal, jobs, intake, actor)
        result = await asyncio.wait_for(
            slack.call("views.open", trigger_id=payload["trigger_id"], view=view), 1.5
        )
        await run_in_threadpool(jobs.bind, view["private_metadata"], result["view"]["id"])
        return {"ok": True}
    if (
        payload.get("type") == "view_submission"
        and payload["view"].get("callback_id") == "audio_mapping"
    ):
        view = payload["view"]
        values = view["state"]["values"]
        mapping = {
            name.removeprefix("speaker_"): item["value"]["selected_option"]["value"]
            for name, item in values.items()
            if name.startswith("speaker_")
        }
        await run_in_threadpool(
            jobs.save_mapping, view["private_metadata"], view["id"], actor, mapping
        )
        return {"response_action": "clear"}
    return None
