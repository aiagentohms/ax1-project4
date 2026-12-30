"""실패 주입으로 최종 실행·음성 처리의 경계 조건을 검증한다."""

import json
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from members.myeongseok.src import speech_api
from members.myeongseok.tools import launch_dispatch as launcher
from members.myeongseok.tools import start_speech
from members.myeongseok.tools.check_dispatch import read_statuses


def test_slow_probes_do_not_multiply_startup_deadline(monkeypatch, tmp_path):
    clock = {"now": 0.0}

    def slow_probe(name):
        clock["now"] += 2.5
        return False

    monkeypatch.setattr(launcher, "ready", slow_probe)
    monkeypatch.setattr(launcher, "port_open", lambda name: False)
    monkeypatch.setattr(launcher.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(
        launcher.time, "sleep", lambda seconds: clock.update(now=clock["now"] + seconds)
    )
    monkeypatch.setattr(
        launcher.subprocess, "Popen", lambda *a, **kw: SimpleNamespace(pid=123, poll=lambda: None)
    )
    with pytest.raises(launcher.LaunchError):
        launcher.ensure_service("slack", [], tmp_path, 3)
    assert clock["now"] <= 6


def test_disabled_audio_does_not_load_gpu_models(monkeypatch, tmp_path):
    calls = []

    @contextmanager
    def lock(folder):
        yield

    monkeypatch.setattr(launcher, "launch_lock", lock)
    monkeypatch.setattr(launcher, "MEMBER", tmp_path)
    monkeypatch.setattr(launcher, "dotenv_values", lambda *a, **kw: {"STT_ENABLED": "false"})
    monkeypatch.setattr(launcher, "ensure_service", lambda name, *args: calls.append(name))
    assert launcher.main() == 0
    assert calls == ["slack", "tunnel"]


@pytest.mark.parametrize(
    "public_status,body,expected",
    [
        (200, {"scope": "slack-intake"}, True),
        (502, {}, False),
        (200, {"scope": "different-app"}, False),
        (200, [], False),
    ],
)
def test_tunnel_readiness_checks_actual_public_forward(monkeypatch, public_status, body, expected):
    original = httpx.Client
    endpoint = "https://sample.ngrok-free.dev"

    def handler(request):
        if request.url.host == "127.0.0.1":
            return httpx.Response(200, json={"endpoints": [{"url": endpoint}]})
        return httpx.Response(public_status, json=body)

    monkeypatch.setattr(launcher, "dotenv_values", lambda *a, **kw: {"NGROK_DEV_URL": endpoint})
    monkeypatch.setattr(
        launcher.httpx,
        "Client",
        lambda **kw: original(transport=httpx.MockTransport(handler), **kw),
    )
    assert launcher.ready("tunnel") is expected


@pytest.mark.parametrize("payload", [[], {"endpoints": None}, {"endpoints": [{"url": None}]}])
def test_malformed_inspector_response_fails_closed(monkeypatch, payload):
    original = httpx.Client
    monkeypatch.setattr(
        launcher,
        "dotenv_values",
        lambda *a, **kw: {"NGROK_DEV_URL": "https://sample.ngrok-free.dev"},
    )
    monkeypatch.setattr(
        launcher.httpx,
        "Client",
        lambda **kw: original(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)), **kw
        ),
    )
    assert not launcher.ready("tunnel")


@pytest.mark.parametrize("pid", [0, -1, 2**40])
def test_invalid_process_ids_are_not_treated_as_live(pid):
    assert not launcher.alive(pid)


def test_long_single_speaker_turn_uses_total_limit_instead_of_short_turn_limit():
    text = "가상 회의의 긴 발언입니다. " * 1000
    rows = speech_api.validate_utterances([{"start": 0, "end": 300, "speaker": 0, "text": text}])
    assert len(rows[0]["text"]) > 10000
    with pytest.raises(ValueError):
        speech_api.validate_utterances(
            [{"start": 0, "end": 300, "speaker": 0, "text": "가" * 200000}]
        )
    with pytest.raises(ValueError):
        speech_api.validate_utterances([{"start": 0, "end": 1, "speaker": 0, "text": "  "}])


def test_speech_request_streams_valid_response_without_redirect_or_proxy(monkeypatch):
    original = httpx.Client
    captured = {}

    def handler(request):
        assert request.url.host == "127.0.0.1"
        assert request.headers["authorization"] == "Bearer dummy"
        return httpx.Response(200, json={"status": "done", "utterances": []})

    def client(**kwargs):
        captured.update(kwargs)
        return original(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(speech_api.httpx, "Client", client)
    api = speech_api.SpeechAPI("http://127.0.0.1:8100", "dummy")
    assert api.request("GET", str(uuid4()))["status"] == "done"
    assert captured["follow_redirects"] is False and captured["trust_env"] is False


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json=[]),
        httpx.Response(200, content=b"not-json"),
        httpx.Response(200, json={"status": "unexpected"}),
        httpx.Response(200, json={"status": []}),
    ],
)
def test_invalid_speech_json_is_rejected(response):
    with pytest.raises(ValueError):
        speech_api.SpeechAPI.read_response(response)


def test_speech_response_size_is_bounded_before_json_parse(monkeypatch):
    monkeypatch.setattr(speech_api, "MAX_SPEECH_RESPONSE_BYTES", 10)
    with pytest.raises(ValueError):
        speech_api.SpeechAPI.read_response(httpx.Response(200, content=b" " * 11))


def test_receiving_conflict_is_retryable_instead_of_permanent_validation_failure():
    with pytest.raises(OSError):
        speech_api.SpeechAPI.read_response(httpx.Response(409))


def test_direct_speech_starter_uses_lock_before_token_or_model_changes(monkeypatch):
    @contextmanager
    def locked(folder):
        raise launcher.LaunchError("another startup in progress")
        yield

    monkeypatch.setattr(start_speech, "reuse_existing", lambda: False)
    monkeypatch.setattr(start_speech, "launch_lock", locked)
    monkeypatch.setattr(start_speech, "run_server", lambda: pytest.fail("duplicate model load"))
    with pytest.raises(launcher.LaunchError):
        start_speech.main()


def test_missing_token_does_not_overwrite_config_for_running_speech(monkeypatch, tmp_path):
    class Socket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def settimeout(self, value):
            pass

        def connect_ex(self, target):
            return 0

    monkeypatch.setattr(start_speech.socket, "socket", Socket)
    monkeypatch.setattr(start_speech, "ROOT", tmp_path)
    (tmp_path / ".env").write_text("SPEECH_TOKEN=\n", encoding="utf-8")
    before = (tmp_path / ".env").read_bytes()
    with pytest.raises(SystemExit):
        start_speech.main()
    assert (tmp_path / ".env").read_bytes() == before


def test_status_check_is_read_only_and_does_not_create_missing_database(tmp_path):
    path = tmp_path / "control.sqlite3"
    assert read_statuses(path) == {}
    assert not path.exists()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE slack_intakes(status TEXT)")
        db.execute("INSERT INTO slack_intakes VALUES('FAILED')")
    before = path.read_bytes()
    assert read_statuses(path) == {"접수": {"FAILED": 1}}
    assert path.read_bytes() == before


def test_recorded_process_exit_is_detected_without_waiting_full_timeout(monkeypatch, tmp_path):
    (tmp_path / "speech.pid.json").write_text('{"pid": 123}')
    live = iter([True, False])
    monkeypatch.setattr(launcher, "ready", lambda name: False)
    monkeypatch.setattr(launcher, "alive", lambda pid: next(live))
    monkeypatch.setattr(
        launcher.subprocess, "Popen", lambda *a, **kw: pytest.fail("duplicate start")
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: pytest.fail("unnecessary waiting"))
    with pytest.raises(launcher.LaunchError):
        launcher.ensure_service("speech", [], tmp_path, 300)
