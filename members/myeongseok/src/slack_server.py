"""서명 검증을 거친 Slack 파일 접수와 회의정보 확인 HTTP 서버."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs

from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .archive_store import ArchiveStore
from .audio_config import enabled as audio_enabled
from .audio_config import maximum, supported
from .audio_previews import prepare_one as prepare_preview
from .audio_store import AudioStore
from .audio_ui import handle_audio
from .audio_worker import audio_step, notify_audio
from .calendar_api import CalendarAPI
from .control import Store
from .drive_api import DriveAPI, DriveSettings
from .drive_watch import DriveWatch, poll_drive, watch_api
from .drive_worker import archive_one, notify_one
from .extraction_store import ExtractionStore
from .extraction_ui import result_modal
from .extraction_worker import extract_one, notify_extraction
from .followup_store import Followups
from .followup_ui import handle as handle_followup
from .followup_worker import FollowupRunner, followup_one
from .live_extraction import LiveExtraction, LiveExtractor, live_openai_extractor
from .notion_api import NotionAPI
from .observability import Telemetry
from .progress_ui import Progress
from .registration_worker import RegistrationRunner, notify_registration, register_one
from .review_operations import ReviewOperations, reassign_modal
from .review_store import Reviews
from .review_ui import final_modal, item_modal, queued_modal, read_edit
from .review_worker import notify_review, review_one
from .service_config import ServiceSettings
from .slack_api import SlackAPI, SlackFailure, verify_signature
from .slack_config import SlackSettings
from .slack_intake import IntakeStore
from .slack_ui import accepted_modal, meeting_modal, read_details, receipt
from .speech_api import SpeechAPI
from .status_canvas import StatusCanvas
from .test_dm import TestDM, notify_test_dm
from .worker_runtime import worker_group
from .workflow import MEMBER, load_api_key


async def quick(function: Any, *args: Any) -> Any:
    # Slack 응답 제한 안에서 끝내고 오래 걸리면 재전송 가능한 오류로 반환합니다.
    try:
        return await asyncio.wait_for(run_in_threadpool(function, *args), timeout=0.8)
    except PermissionError:
        raise
    except (asyncio.TimeoutError, OSError, sqlite3.Error):
        raise HTTPException(503, "일시적인 저장소 오류입니다.") from None


async def process_one(intakes: IntakeStore, api: Any, watcher: DriveWatch | None = None) -> bool:
    row = await run_in_threadpool(intakes.claim)
    if row is None:
        return False
    try:
        if row["file_id"].startswith("drive:"):
            if watcher is None:
                raise ValueError("Drive 직접 입력 연결이 필요합니다.")
            file = await run_in_threadpool(watcher.metadata, row["id"])
        else:
            info = await api.call("files.info", file=row["file_id"])
            file = info.get("file", {})
        filename = file.get("name", "")
        if not isinstance(filename, str) or not supported(filename):
            await api.call(
                "chat.postMessage",
                channel=row["channel"],
                text="현재 접수는 .txt·.md 전사본만 지원합니다. 녹음 파일은 전사본으로 변환해 올려 주세요.",
            )
            raise ValueError("지원하는 전사본 확장자가 아닙니다.")
        if not 0 < int(file.get("size", 0)) <= maximum(filename):
            raise ValueError("입력 파일 크기 제한을 초과했습니다.")
        if file.get("is_external") or file.get("mode") == "external":
            raise ValueError("Slack에 직접 올린 파일만 접수합니다.")
        response = await api.call("chat.postMessage", **receipt(row, filename))
        message_ts = response.get("ts")
        if not isinstance(message_ts, str):
            raise SlackFailure()
        await run_in_threadpool(
            intakes.complete, row["id"], filename, int(file.get("size", 0)), message_ts
        )
    except SlackFailure as exc:
        await run_in_threadpool(intakes.fail, row, "SlackFailure", exc.retryable)
    except Exception as exc:
        # 파일명·내용·토큰·API 응답 원문을 오류 로그에 남기지 않습니다.
        await run_in_threadpool(intakes.fail, row, type(exc).__name__, False)
    return True


def create_app(
    settings: SlackSettings | None = None,
    api: Any = None,
    store: Store | None = None,
    worker_enabled: bool = True,
    drive_api: Any = None,
    extractor: LiveExtractor | None = None,
    registration_settings: ServiceSettings | None = None,
    followup_service: FollowupRunner | None = None,
) -> FastAPI:
    settings = settings or SlackSettings.load()
    store = store or Store(MEMBER / "data" / "control.sqlite3")
    intakes = IntakeStore(store, settings)
    intakes.bootstrap()
    api = api or SlackAPI(settings.bot_token.get_secret_value())
    archives = ArchiveStore(intakes)
    audio_jobs = AudioStore(archives)
    speech = SpeechAPI.load() if worker_enabled and audio_enabled() else None
    watcher = None
    if (
        worker_enabled
        and (
            dotenv_values(MEMBER / ".env", interpolate=False).get("DRIVE_WATCH_ENABLED") or "false"
        ).lower()
        == "true"
    ):
        watcher = DriveWatch(intakes, watch_api())
    if drive_api is None and worker_enabled:
        try:
            drive_api = DriveAPI(DriveSettings.load())
        except ValueError:
            # 설정 전에는 승인된 요청을 대기 상태로 보존합니다.
            pass
    jobs = ExtractionStore(archives)
    if registration_settings is None and worker_enabled:
        if (
            dotenv_values(MEMBER / ".env", interpolate=False).get("REGISTRATION_ENABLED") or "false"
        ).lower() == "true":
            registration_settings = ServiceSettings.load()
    reviews = Reviews(jobs, registration_settings.target() if registration_settings else None)
    progress = Progress(store)
    test_dm = (
        TestDM(store, settings.admin)
        if worker_enabled
        and (
            dotenv_values(MEMBER / ".env", interpolate=False).get("SLACK_TEST_DM_ENABLED")
            or "false"
        ).lower()
        == "true"
        else None
    )
    review_operations = ReviewOperations(reviews, settings.admin) if test_dm is not None else None
    registration_runner = None
    followup_runner = followup_service
    status_canvas = None
    if registration_settings:
        registration_runner = RegistrationRunner(
            reviews.registrations,
            registration_settings.target(),
            NotionAPI(
                registration_settings.notion_token.get_secret_value(),
                registration_settings.notion_source,
            ),
            CalendarAPI(
                registration_settings.google_client_id.get_secret_value(),
                registration_settings.google_client_secret.get_secret_value(),
                registration_settings.calendar_token.get_secret_value(),
                registration_settings.calendar_id,
            ),
        )
        if test_dm is not None:
            followups = Followups(reviews, settings.admin)
            followup_runner = FollowupRunner(
                followups,
                registration_settings.target(),
                registration_runner.services["notion"],
                registration_runner.services["calendar"],
            )
            if (
                dotenv_values(MEMBER / ".env", interpolate=False).get("SLACK_CANVAS_ENABLED")
                or "false"
            ).lower() == "true":
                status_canvas = StatusCanvas(followups, settings.team)
    if extractor is None and worker_enabled and drive_api is not None:
        try:
            extractor = live_openai_extractor(load_api_key())
        except ValueError:
            pass
    telemetry = Telemetry.load() if worker_enabled else Telemetry()
    pipeline = (
        LiveExtraction(
            jobs,
            watcher.api if watcher else drive_api,
            extractor,
            store.path.with_name("live_checkpoints.sqlite3"),
            telemetry=telemetry,
        )
        if drive_api is not None and extractor is not None
        else None
    )

    async def input_cycle() -> bool:
        # 원본 다운로드와 LLM 대기는 승인된 업무 반영 워커를 막지 않는다.
        if watcher is not None:
            await poll_drive(watcher)
        processed = await process_one(intakes, api, watcher)
        if drive_api is not None:
            processed = await archive_one(archives, api, drive_api, watcher) or processed
            processed = await notify_one(archives, api) or processed
            if speech is not None:
                processed = (
                    await run_in_threadpool(
                        audio_step,
                        audio_jobs,
                        speech,
                        drive_api,
                        watcher.api if watcher else drive_api,
                    )
                    or processed
                )
                processed = (
                    await run_in_threadpool(
                        prepare_preview,
                        audio_jobs,
                        drive_api,
                        watcher.api if watcher else drive_api,
                    )
                    or processed
                )
                processed = await notify_audio(audio_jobs, api) or processed
        if pipeline is not None:
            processed = await extract_one(jobs, pipeline) or processed
            processed = await notify_extraction(jobs, api) or processed
        return processed

    async def operations_cycle() -> bool:
        processed = await review_one(reviews)
        processed = await notify_review(reviews, api) or processed
        if registration_runner is not None:
            processed = await register_one(registration_runner) or processed
            processed = await notify_registration(reviews.registrations, intakes, api) or processed
        if test_dm is not None:
            await run_in_threadpool(review_operations.tick)
            if followup_runner is not None:
                processed = await followup_one(followup_runner) or processed
            processed = await notify_test_dm(test_dm, api) or processed
        if status_canvas is not None:
            processed = await status_canvas.update(api) or processed
        return processed

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        cycles = (
            {
                "input": input_cycle,
                "operations": operations_cycle,
                "progress": lambda: progress.tick(api),
            }
            if worker_enabled
            else {}
        )
        try:
            async with worker_group(cycles):
                yield
        finally:
            await run_in_threadpool(telemetry.shutdown)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.intakes = intakes
    app.state.audio_jobs = audio_jobs
    app.state.extractions = jobs
    app.state.reviews = reviews

    @app.middleware("http")
    async def slack_deadline(request: Request, call_next: Any):
        if not request.url.path.startswith("/slack/"):
            return await call_next(request)
        try:
            return await asyncio.wait_for(call_next(request), timeout=2.6)
        except asyncio.TimeoutError:
            return JSONResponse(
                {"detail": "처리가 지연됐습니다. 다시 시도해 주세요."}, status_code=503
            )

    async def verified_body(request: Request) -> bytes:
        parts = bytearray()
        async for part in request.stream():
            parts.extend(part)
            if len(parts) > 1_000_000:
                raise HTTPException(413, "요청 본문이 너무 큽니다.")
        body = bytes(parts)
        if not verify_signature(
            settings.signing_secret.get_secret_value(),
            body,
            request.headers.get("x-slack-request-timestamp", ""),
            request.headers.get("x-slack-signature", ""),
        ):
            raise HTTPException(401, "Slack 요청을 확인할 수 없습니다.")
        return body

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok", "scope": "slack-intake"}

    @app.post("/slack/events")
    async def events(request: Request) -> JSONResponse:
        body = await verified_body(request)
        try:
            payload = json.loads(body)
            if payload.get("type") == "url_verification":
                return JSONResponse({"challenge": str(payload["challenge"])})
            if payload.get("team_id") != settings.team:
                raise HTTPException(403, "허용된 워크스페이스가 아닙니다.")
            if payload.get("type") != "event_callback":
                return JSONResponse({"ok": True})
            await quick(intakes.enqueue, payload.get("event_id", ""), payload.get("event", {}))
            # 외부 API·다운로드·LLM 호출 전에 영속 접수 후 즉시 응답합니다.
            return JSONResponse({"ok": True})
        except (ValueError, KeyError, TypeError, AttributeError):
            raise HTTPException(400, "이벤트 형식이 맞지 않습니다.") from None

    @app.post("/slack/interactions")
    async def interactions(request: Request) -> JSONResponse:
        body = await verified_body(request)
        try:
            payload = json.loads(parse_qs(body.decode("utf-8"))["payload"][0])
            if payload.get("team", {}).get("id") != settings.team:
                raise HTTPException(403, "허용된 워크스페이스가 아닙니다.")
            actor = payload["user"]["id"]
            if speech is not None:
                try:
                    audio_response = await handle_audio(audio_jobs, api, payload, actor)
                except (SlackFailure, asyncio.TimeoutError):
                    raise HTTPException(503, "화자 확인 화면을 다시 열어 주세요.") from None
                if audio_response is not None:
                    return JSONResponse(audio_response)
            if followup_runner is not None:
                try:
                    followup_response = await handle_followup(
                        followup_runner.jobs, api, payload, actor
                    )
                except (SlackFailure, asyncio.TimeoutError):
                    raise HTTPException(
                        503, "후속 관리 화면을 열지 못했습니다. 다시 열어 주세요."
                    ) from None
                if followup_response is not None:
                    return JSONResponse(followup_response)
            if payload.get("type") == "block_actions":
                action = payload["actions"][0]
                if action.get("action_id") == "review_back":
                    view = payload.get("view", {})
                    if view.get("callback_id") != "review_final" or action.get("value") != view.get(
                        "private_metadata"
                    ):
                        raise PermissionError("최종 확인 화면에서만 돌아갈 수 있습니다.")
                    intake = await quick(
                        reviews.return_to_review, view["private_metadata"], view["id"], actor
                    )
                    job = await quick(jobs.can_view, intake, actor)
                    snapshot = await quick(reviews.snapshot, intake, actor)
                    try:
                        # https://docs.slack.dev/reference/methods/views.update/
                        await asyncio.wait_for(
                            api.call(
                                "views.update",
                                view_id=view["id"],
                                hash=view["hash"],
                                view=result_modal(job, 0, snapshot),
                            ),
                            1.5,
                        )
                    except (SlackFailure, asyncio.TimeoutError):
                        raise HTTPException(
                            503, "목록을 열지 못했습니다. 뒤로가기 버튼을 다시 눌러 주세요."
                        ) from None
                    return JSONResponse({"ok": True})
                if action.get("action_id") in {"review_reassign", "review_reopen"}:
                    if (
                        review_operations is None
                        or payload.get("view", {}).get("callback_id") != "extraction_result"
                    ):
                        raise PermissionError("허용된 검토 화면이 아닙니다.")
                    value = json.loads(action["value"])
                    if action["action_id"] == "review_reopen":
                        await quick(reviews.reopen_held, value["id"], actor, int(value["version"]))
                        job = await quick(jobs.can_view, value["id"], actor)
                        snapshot = await quick(reviews.snapshot, value["id"], actor)
                        view = result_modal(job, 0, snapshot)
                    else:
                        view = await quick(
                            reassign_modal, reviews, value["id"], actor, int(value["version"])
                        )
                        with store.connect() as db:
                            db.execute(
                                "UPDATE human_review_views SET view_id=? WHERE nonce=?",
                                (payload["view"]["id"], view["private_metadata"]),
                            )
                    await asyncio.wait_for(
                        api.call(
                            "views.update",
                            view_id=payload["view"]["id"],
                            hash=payload["view"]["hash"],
                            view=view,
                        ),
                        1.5,
                    )
                    return JSONResponse({"ok": True})
                if action.get("action_id") == "extraction_view":
                    channel = payload.get("channel", {}).get("id")
                    if (channel is not None and channel != settings.channel) or (
                        channel is None
                        and payload.get("view", {}).get("callback_id") != "extraction_result"
                    ):
                        raise HTTPException(403, "허용된 결과 화면이 아닙니다.")
                    value = json.loads(action["value"])
                    job = await quick(jobs.can_view, value["id"], actor)
                    review = await quick(reviews.snapshot, value["id"], actor)
                    view = result_modal(job, int(value.get("page", 0)), review)
                    try:
                        if payload.get("view", {}).get("callback_id") == "extraction_result":
                            # https://docs.slack.dev/reference/methods/views.update/
                            await asyncio.wait_for(
                                api.call(
                                    "views.update",
                                    view_id=payload["view"]["id"],
                                    hash=payload["view"]["hash"],
                                    view=view,
                                ),
                                timeout=1.5,
                            )
                        else:
                            await asyncio.wait_for(
                                api.call("views.open", trigger_id=payload["trigger_id"], view=view),
                                timeout=1.5,
                            )
                    except (SlackFailure, asyncio.TimeoutError):
                        raise HTTPException(
                            503, "결과창을 열지 못했습니다. 버튼을 다시 눌러 주세요."
                        ) from None
                    return JSONResponse({"ok": True})
                if action.get("action_id") in {"review_edit", "review_final"}:
                    if payload.get("view", {}).get("callback_id") != "extraction_result":
                        raise HTTPException(403, "허용된 검토 화면이 아닙니다.")
                    value = json.loads(action["value"])
                    mode = "item" if action["action_id"] == "review_edit" else "final"
                    nonce, snapshot = await quick(
                        reviews.open_form,
                        value["id"],
                        actor,
                        int(value["version"]),
                        mode,
                        payload["view"]["id"],
                        value.get("position"),
                    )
                    view = (
                        item_modal(snapshot, int(value["position"]), nonce)
                        if mode == "item"
                        else final_modal(snapshot, nonce)
                    )
                    try:
                        await asyncio.wait_for(
                            api.call(
                                "views.update",
                                view_id=payload["view"]["id"],
                                hash=payload["view"]["hash"],
                                view=view,
                            ),
                            timeout=1.5,
                        )
                    except (SlackFailure, asyncio.TimeoutError):
                        raise HTTPException(
                            503, "검토창을 열지 못했습니다. 결과를 다시 열어 주세요."
                        ) from None
                    return JSONResponse({"ok": True})
                if action.get("action_id") != "intake_info":
                    return JSONResponse({"ok": True})
                if payload.get("channel", {}).get("id") != settings.channel:
                    raise HTTPException(403, "허용된 채널이 아닙니다.")
                value = json.loads(action["value"])
                row = await quick(intakes.can_edit, value["id"], actor, int(value["version"]))
                members = await quick(intakes.members)
                view = meeting_modal(row, members, settings.project)
                try:
                    # trigger_id는 3초 후 만료하므로 대기 큐에 넣지 않습니다.
                    result = await asyncio.wait_for(
                        api.call("views.open", trigger_id=payload["trigger_id"], view=view),
                        timeout=1.5,
                    )
                except (SlackFailure, asyncio.TimeoutError):
                    raise HTTPException(
                        503, "입력창을 열지 못했습니다. 버튼을 다시 눌러 주세요."
                    ) from None
                await quick(
                    intakes.save_view, result["view"]["id"], row["id"], actor, row["version"]
                )
                return JSONResponse({"ok": True})
            if (
                payload.get("type") == "view_submission"
                and payload["view"].get("callback_id") == "review_reassign"
            ):
                if review_operations is None:
                    raise PermissionError("교체 기능이 활성화되지 않았습니다.")
                view = payload["view"]
                try:
                    with store.connect() as db:
                        bound = reviews.bound_view(
                            db, view["private_metadata"], view["id"], actor, "reassign"
                        )
                    selected = view["state"]["values"]["approver"]["value"]["selected_option"][
                        "value"
                    ]
                    await quick(
                        review_operations.reassign,
                        bound["intake"],
                        actor,
                        bound["version"],
                        selected,
                    )
                    return JSONResponse({"response_action": "clear"})
                except ValueError:
                    return JSONResponse(
                        {
                            "response_action": "errors",
                            "errors": {
                                "approver": "새 승인 권한과 최신 검토 화면을 확인해 주세요."
                            },
                        }
                    )
            if payload.get("type") == "view_submission" and payload["view"].get("callback_id") in {
                "review_item",
                "review_final",
            }:
                view = payload["view"]
                mode = view["callback_id"]
                try:
                    if mode == "review_item":
                        edit = read_edit(view["state"]["values"])
                        intake = await quick(
                            reviews.save_item, view["private_metadata"], view["id"], actor, edit
                        )
                        job = await quick(jobs.can_view, intake, actor)
                        snapshot = await quick(reviews.snapshot, intake, actor)
                        response_view = result_modal(job, 0, snapshot)
                    else:
                        selection = (
                            view["state"]["values"]["confirm"]["value"].get("selected_option") or {}
                        )
                        if selection.get("value") not in {"approve", "reject"}:
                            raise ValueError("최종 승인 확인을 선택해 주세요.")
                        intake = await quick(
                            reviews.queue_approval,
                            view["private_metadata"],
                            view["id"],
                            actor,
                            selection["value"],
                        )
                        snapshot = await quick(reviews.snapshot, intake, actor)
                        response_view = queued_modal(bool(snapshot.get("execution_status")))
                        if selection["value"] == "reject":
                            response_view["blocks"][0]["text"]["text"] = (
                                "전체 등록 거절 요청을 저장했습니다. 영속 결정 처리 후 안내하며 업무는 등록하지 않습니다."
                            )
                    return JSONResponse({"response_action": "update", "view": response_view})
                except (ValueError, KeyError, TypeError):
                    return JSONResponse(
                        {
                            "response_action": "errors",
                            "errors": {
                                "disposition"
                                if mode == "review_item"
                                else "confirm": "항목·담당자·기한·최신 화면 여부를 확인해 주세요. 이미 수정·승인했다면 결과를 다시 열어 주세요."
                            },
                        }
                    )
            if (
                payload.get("type") == "view_submission"
                and payload["view"].get("callback_id") == "meeting_intake"
            ):
                try:
                    details = read_details(payload["view"]["state"]["values"])
                    await quick(intakes.submit, payload["view"]["id"], actor, details)
                except (ValueError, KeyError, TypeError):
                    return JSONResponse(
                        {
                            "response_action": "errors",
                            "errors": {
                                "attendees": "필수 항목과 프로젝트 명단·결정권자·승인자를 확인해 주세요."
                            },
                        }
                    )
                return JSONResponse(accepted_modal())
            return JSONResponse({"ok": True})
        except PermissionError:
            raise HTTPException(403, "이 요청을 처리할 권한이 없습니다.") from None
        except (ValueError, KeyError, TypeError, AttributeError):
            raise HTTPException(400, "입력 형식 또는 접수 상태를 확인해 주세요.") from None

    return app


def main() -> int:
    import uvicorn

    for stream in [sys.stdout, sys.stderr]:
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Slack 파일 접수 HTTP 서버")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    try:
        app = create_app()
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    uvicorn.run(app, host="127.0.0.1", port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
