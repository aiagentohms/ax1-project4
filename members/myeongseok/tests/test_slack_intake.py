"""실제 Slack 없이 서명·접수·입력창·권한 경계를 검사합니다."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
from fastapi.testclient import TestClient

from members.myeongseok.src.control import Store
from members.myeongseok.src.slack_api import SlackAPI, SlackFailure, verify_signature
from members.myeongseok.src.slack_config import SlackSettings
from members.myeongseok.src.slack_intake import IntakeStore
from members.myeongseok.src.slack_server import create_app, process_one


class FakeSlack:
    def __init__(self):
        self.calls = []
        self.filename = "meeting.txt"
        self.external = False
        self.fail = False

    async def call(self, method: str, **payload: Any) -> dict[str, Any]:
        self.calls.append((method, payload))
        if self.fail:
            raise SlackFailure(retryable=True)
        if method == "files.info":
            return {
                "ok": True,
                "file": {"name": self.filename, "size": 100, "is_external": self.external},
            }
        if method == "chat.postMessage":
            return {"ok": True, "ts": "123.456"}
        if method == "views.open":
            return {"ok": True, "view": {"id": "VTEST"}}
        raise AssertionError("허용하지 않은 테스트 메서드")


def headers(body: bytes, timestamp: str | None = None) -> dict[str, str]:
    timestamp = timestamp or str(int(time.time()))
    signature = (
        "v0="
        + hmac.new(
            b"test-signing", b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256
        ).hexdigest()
    )
    return {"x-slack-request-timestamp": timestamp, "x-slack-signature": signature}


def event(
    event_id: str = "E1", file: str = "F1", channel: str = "CINTAKE", user: str = "UADMIN"
) -> dict[str, Any]:
    return {
        "type": "event_callback",
        "team_id": "TTEST",
        "event_id": event_id,
        "event": {"type": "file_shared", "file_id": file, "channel_id": channel, "user_id": user},
    }


def post(client: TestClient, path: str, payload: dict[str, Any], interaction: bool = False):
    body = (
        urlencode({"payload": json.dumps(payload)}) if interaction else json.dumps(payload)
    ).encode()
    return client.post(path, content=body, headers=headers(body))


@pytest.fixture
def setup(tmp_path: Path):
    settings = SlackSettings(
        bot_token="xoxb-test",
        signing_secret="test-signing",
        team="TTEST",
        channel="CINTAKE",
        admin="UADMIN",
        project="test",
    )
    store = Store(tmp_path / "control.sqlite3")
    api = FakeSlack()
    app = create_app(settings, api, store, worker_enabled=False)
    intakes = app.state.intakes
    intakes.add_member("UOTHER", "동료", "개발")
    intakes.add_member("UAPPROVER", "승인자", "관리", True)
    return TestClient(app), intakes, api


def prepare(setup):
    client, intakes, api = setup
    assert post(client, "/slack/events", event()).status_code == 200
    with intakes.store.connect() as db:
        intake = db.execute("SELECT id FROM slack_intakes").fetchone()[0]
    asyncio.run(process_one(intakes, api))
    return intake


def open_payload(intake: str, actor: str = "UADMIN") -> dict[str, Any]:
    return {
        "type": "block_actions",
        "team": {"id": "TTEST"},
        "channel": {"id": "CINTAKE"},
        "user": {"id": actor},
        "trigger_id": "trigger-test",
        "actions": [
            {"action_id": "intake_info", "value": json.dumps({"id": intake, "version": 1})}
        ],
    }


def submit_payload(actor: str = "UADMIN") -> dict[str, Any]:
    def multi(*names: str) -> dict[str, Any]:
        return {"value": {"selected_options": [{"value": name} for name in names]}}

    return {
        "type": "view_submission",
        "team": {"id": "TTEST"},
        "user": {"id": actor},
        "view": {
            "id": "VTEST",
            "callback_id": "meeting_intake",
            "state": {
                "values": {
                    "title": {"value": {"value": "가상 회의"}},
                    "date": {"value": {"selected_date": "2026-12-23"}},
                    "attendees": multi("UADMIN", "UOTHER"),
                    "decision_makers": multi("UADMIN"),
                    "candidates": multi("UAPPROVER"),
                    "unlinked_candidates": {"value": {"value": "추가 후보"}},
                    "approver": {"value": {"selected_option": {"value": "UAPPROVER"}}},
                }
            },
        },
    }


def test_signature_valid_and_tampering_rejected():
    body = b'{"hello":"world"}'
    signed = headers(body)
    assert verify_signature(
        "test-signing", body, signed["x-slack-request-timestamp"], signed["x-slack-signature"]
    )
    assert not verify_signature(
        "test-signing",
        body + b"x",
        signed["x-slack-request-timestamp"],
        signed["x-slack-signature"],
    )
    old = headers(body, str(int(time.time()) - 301))
    assert not verify_signature(
        "test-signing", body, old["x-slack-request-timestamp"], old["x-slack-signature"]
    )
    assert not verify_signature("test-signing", body, "abc", "invalid")


def test_health_and_signed_url_verification(setup):
    client, _, api = setup
    assert client.get("/healthz").json()["status"] == "ok"
    result = post(client, "/slack/events", {"type": "url_verification", "challenge": "abc"})
    assert result.json() == {"challenge": "abc"}
    assert client.post("/slack/events", json={}).status_code == 401
    assert not api.calls


def test_event_ack_is_durable_without_api_and_deduplicated(setup):
    client, intakes, api = setup
    for payload in [event(), event(), event("E2")]:
        assert post(client, "/slack/events", payload).status_code == 200
    assert not api.calls
    with intakes.store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM slack_intakes").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM slack_events").fetchone()[0] == 2
    assert asyncio.run(process_one(intakes, api))
    assert not asyncio.run(process_one(intakes, api))
    assert [call[0] for call in api.calls] == ["files.info", "chat.postMessage"]


@pytest.mark.parametrize("channel,user", [("COTHER", "UADMIN"), ("CINTAKE", "USTRANGER")])
def test_other_channel_and_unregistered_uploader_are_ignored(setup, channel, user):
    client, intakes, _ = setup
    assert post(client, "/slack/events", event(channel=channel, user=user)).status_code == 200
    assert intakes.claim() is None


def test_other_team_and_oversized_requests_rejected(setup):
    client, _, _ = setup
    payload = event()
    payload["team_id"] = "TOTHER"
    assert post(client, "/slack/events", payload).status_code == 403
    body = b"x" * 1_000_001
    assert client.post("/slack/events", content=body, headers=headers(body)).status_code == 413


def test_modal_contains_roles_and_no_guessed_meeting_date(setup):
    intake = prepare(setup)
    client, _, api = setup
    result = post(client, "/slack/interactions", open_payload(intake), True)
    assert result.status_code == 200
    method, params = api.calls[-1]
    assert method == "views.open"
    fields = {block["block_id"]: block for block in params["view"]["blocks"] if "block_id" in block}
    assert {
        "attendees",
        "decision_makers",
        "candidates",
        "unlinked_candidates",
        "approver",
    } <= fields.keys()
    assert "initial_date" not in fields["date"]["element"]
    assert {option["value"] for option in fields["approver"]["element"]["options"]} == {
        "UADMIN",
        "UAPPROVER",
    }


def test_meeting_submit_is_approved_once_without_processing(setup):
    intake = prepare(setup)
    client, intakes, api = setup
    post(client, "/slack/interactions", open_payload(intake), True)
    for _ in range(2):
        result = post(client, "/slack/interactions", submit_payload(), True)
        assert result.status_code == 200 and result.json()["response_action"] == "update"
    stored = intakes.get(intake)
    assert stored["status"] == "APPROVED_FOR_PROCESSING"
    details = json.loads(stored["details"])
    assert details["date"] == "2026-12-23" and details["candidates"] == ["UAPPROVER"]
    assert "UAPPROVER" not in details["attendees"]
    with intakes.store.connect() as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM audit WHERE action='ARCHIVE_ANALYSIS_APPROVED'"
            ).fetchone()[0]
            == 1
        )
    assert not any(
        method not in {"files.info", "chat.postMessage", "views.open"} for method, _ in api.calls
    )


def test_wrong_actor_cannot_open_or_submit(setup):
    intake = prepare(setup)
    client, intakes, _ = setup
    assert (
        post(client, "/slack/interactions", open_payload(intake, "UOTHER"), True).status_code == 403
    )
    post(client, "/slack/interactions", open_payload(intake), True)
    assert post(client, "/slack/interactions", submit_payload("UOTHER"), True).status_code == 403
    assert intakes.get(intake)["status"] == "WAITING_INFO"


@pytest.mark.parametrize(
    "kind", ["unregistered", "nonattendee_decider", "not_approver", "missing_date"]
)
def test_invalid_form_keeps_pending(setup, kind):
    intake = prepare(setup)
    client, intakes, _ = setup
    post(client, "/slack/interactions", open_payload(intake), True)
    payload = submit_payload()
    values = payload["view"]["state"]["values"]
    if kind == "unregistered":
        values["candidates"]["value"]["selected_options"] = [{"value": "USTRANGER"}]
    elif kind == "nonattendee_decider":
        values["decision_makers"]["value"]["selected_options"] = [{"value": "UAPPROVER"}]
    elif kind == "not_approver":
        values["approver"]["value"]["selected_option"] = {"value": "UOTHER"}
    else:
        values["date"]["value"]["selected_date"] = None
    result = post(client, "/slack/interactions", payload, True)
    assert result.json()["response_action"] == "errors"
    assert intakes.get(intake)["status"] == "WAITING_INFO"


@pytest.mark.parametrize("filename,external", [("recording.m4a", False), ("meeting.txt", True)])
def test_unsupported_or_remote_file_is_not_accepted(setup, filename, external, monkeypatch):
    monkeypatch.setattr("members.myeongseok.src.audio_config.enabled", lambda: False)
    client, intakes, api = setup
    api.filename, api.external = filename, external
    post(client, "/slack/events", event())
    asyncio.run(process_one(intakes, api))
    with intakes.store.connect() as db:
        assert db.execute("SELECT status FROM slack_intakes").fetchone()[0] == "FAILED"


def test_worker_has_bounded_retries(setup, monkeypatch):
    import members.myeongseok.src.slack_intake as module

    client, intakes, api = setup
    clock = [1000.0]
    monkeypatch.setattr(module.time, "time", lambda: clock[0])
    api.fail = True
    post(client, "/slack/events", event())
    for _ in range(4):
        asyncio.run(process_one(intakes, api))
        clock[0] += 1000
    assert not asyncio.run(process_one(intakes, api))
    with intakes.store.connect() as db:
        row = db.execute("SELECT status,attempts FROM slack_intakes").fetchone()
        assert row["status"] == "FAILED" and row["attempts"] == 4


def test_restart_keeps_approved_intake(setup):
    intake = prepare(setup)
    client, intakes, _ = setup
    post(client, "/slack/interactions", open_payload(intake), True)
    post(client, "/slack/interactions", submit_payload(), True)
    reopened = IntakeStore(Store(intakes.store.path), intakes.settings)
    assert reopened.get(intake)["status"] == "APPROVED_FOR_PROCESSING"


def test_settings_do_not_fallback_to_environment(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("OPENAI_API_KEY=not-used\n", encoding="utf-8")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "must-not-be-read")
    with pytest.raises(ValueError, match="SLACK_BOT_TOKEN"):
        SlackSettings.load(path)


def test_slack_http_calls_do_not_follow_redirects_or_leak_errors(monkeypatch):
    original = httpx.AsyncClient
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(302, headers={"location": "https://example.invalid"})

    def client(**kwargs):
        return original(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "AsyncClient", client)
    with pytest.raises(SlackFailure) as error:
        asyncio.run(SlackAPI("test-secret").call("files.info", file="F1"))
    assert len(requests) == 1
    assert requests[0].url.host == "slack.com"
    assert requests[0].method == "GET"
    assert requests[0].url.params["file"] == "F1"
    assert requests[0].content == b""
    assert "test-secret" not in str(error.value)
