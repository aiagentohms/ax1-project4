"""원클릭 실행의 중복 방지·준비 대기·실패 중단을 실제 프로세스 생성 없이 확인한다."""

from types import SimpleNamespace

import pytest

from members.myeongseok.tools import launch_dispatch as launcher


def test_ready_service_is_reused_without_spawning(monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, "ready", lambda name: True)
    monkeypatch.setattr(
        launcher.subprocess, "Popen", lambda *a, **kw: pytest.fail("duplicate process")
    )
    launcher.ensure_service("slack", [], tmp_path, 1)


def test_pending_recorded_process_is_not_started_twice(monkeypatch, tmp_path):
    (tmp_path / "speech.pid.json").write_text('{"pid": 123}')
    attempts = iter([False, False, True])
    monkeypatch.setattr(launcher, "ready", lambda name: next(attempts))
    monkeypatch.setattr(launcher, "alive", lambda pid: True)
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        launcher.subprocess, "Popen", lambda *a, **kw: pytest.fail("duplicate model load")
    )
    launcher.ensure_service("speech", [], tmp_path, 3)


def test_occupied_unrecognized_port_prevents_spawn(monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, "ready", lambda name: False)
    monkeypatch.setattr(launcher, "port_open", lambda name: True)
    monkeypatch.setattr(
        launcher.subprocess, "Popen", lambda *a, **kw: pytest.fail("unsafe duplicate")
    )
    with pytest.raises(launcher.LaunchError):
        launcher.ensure_service("slack", [], tmp_path, 2)


def test_new_process_has_no_token_arguments_and_waits_for_health(monkeypatch, tmp_path):
    probes = iter([False, False, True])
    captured = {}
    monkeypatch.setattr(launcher, "ready", lambda name: next(probes))
    monkeypatch.setattr(launcher, "port_open", lambda name: False)
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)

    def spawn(arguments, **kwargs):
        captured.update(arguments=arguments, **kwargs)
        return SimpleNamespace(pid=123, poll=lambda: None)

    monkeypatch.setattr(launcher.subprocess, "Popen", spawn)
    launcher.ensure_service("slack", ["-m", "members.myeongseok.src.slack_server"], tmp_path, 3)
    assert captured["arguments"][-1] == "members.myeongseok.src.slack_server"
    assert "env" not in captured
    assert captured["stdin"] == launcher.subprocess.DEVNULL
    assert (tmp_path / "slack.pid.json").exists()


def test_early_exit_is_reported_instead_of_claiming_ready(monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, "ready", lambda name: False)
    monkeypatch.setattr(launcher, "port_open", lambda name: False)
    monkeypatch.setattr(
        launcher.subprocess, "Popen", lambda *a, **kw: SimpleNamespace(pid=123, poll=lambda: 1)
    )
    with pytest.raises(launcher.LaunchError):
        launcher.ensure_service("speech", [], tmp_path, 3)
