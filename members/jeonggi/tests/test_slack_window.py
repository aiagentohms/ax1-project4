"""Windows 창의 시험 범위, HTTPS-루프백 연결 및 정확한 Drive 구독 종료를 검증한다."""
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
import http.client
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from test_drive_intake import FakeDrive, FakeSlack, _FOLDER, _SETTINGS, _URL
from test_speaker_review import FixtureLLM, FixtureSpeech
from jeonggi_workflow.config import DriveSettings, Settings
from jeonggi_workflow.integrations.drive import DriveRequestError
from jeonggi_workflow.server import create_server, main as serve
from jeonggi_workflow.storage.drive_intake import DriveStore
from jeonggi_workflow.window_lifecycle import WindowError, run_window
from jeonggi_workflow.windows_slack_launcher import load_config
from jeonggi_workflow.workflow.drive_intake import DriveFeed
from jeonggi_workflow.workflow.extract_contract import ModelProfile
from jeonggi_workflow.workflow.slack_intake import SlackIntake


class SlackWindowTests(unittest.TestCase):
    def test_private_modal_is_explicitly_opt_in(self) -> None:
        import inspect
        from jeonggi_workflow.integrations.slack import intake_modal

        self.assertIs(inspect.signature(intake_modal).parameters["private_meeting"].default, False)

    def test_production_entrypoint_wires_the_optional_review_worker_without_real_accounts(self) -> None:
        from jeonggi_workflow.workflow import slack_review

        with TemporaryDirectory(prefix="slack-window-") as root:
            fixture = Path(root)
            runtime = fixture / "runtime"
            intake_env = fixture / ".env"
            intake_env.touch()
            model = ModelProfile(alias="fixture", runtime="fixture", model_id="fixture", base_url="http://127.0.0.1")
            drive = FakeDrive()
            args = ["--project-dir", str(runtime), "--intake-env", str(intake_env),
                    "--port", "0", "--review-port", "0", "--slack-intake", "--drive-intake",
                    "--drive-transcribe", "--speaker-review", "--slack-review", "--llm-profile-file", "model.toml", "--llm", "fixture"]
            stop = Event()
            statuses: list[str] = []

            def status(text: str) -> None:
                statuses.append(text)
                if text.startswith("준비 완료"):
                    stop.set()

            with (patch("jeonggi_workflow.server.SlackSettings.from_dotenv", return_value=_SETTINGS) as slack_config,
                  patch("jeonggi_workflow.server.DriveSettings.from_dotenv", return_value=DriveSettings(_FOLDER, fixture / "oauth/.env")) as drive_config,
                  patch("jeonggi_workflow.server.DriveOAuth.from_dotenv"),
                  patch("jeonggi_workflow.server.SlackWebAPI"), patch("jeonggi_workflow.server.GoogleDriveAPI", return_value=drive),
                  patch("jeonggi_workflow.server.load_profile", return_value=model),
                  patch("jeonggi_workflow.server.create_backend", return_value=FixtureLLM()),
                  patch("jeonggi_workflow.server.engine_config"),
                  patch("jeonggi_workflow.server.LocalSpeechBackend", return_value=FixtureSpeech()),
                  patch.object(slack_review, "SlackReviewWebAPI") as review_api,
                  patch("jeonggi_workflow.window_lifecycle._probe", return_value=True)):
                serve(args, stop=stop, watch_address=_URL, display=status)
                slack_config.assert_called_once_with(intake_env.resolve())
                drive_config.assert_called_once_with(intake_env.resolve())
                review_api.return_value.check.assert_called_once_with(samples=False)
                review_api.return_value.open_dm.assert_not_called()
            self.assertTrue(any(text.startswith("준비 완료") for text in statuses))
            self.assertFalse((runtime / ".env").exists())
            self.assertFalse(Settings(fixture).sqlite_path.exists())
            saved = DriveStore(Settings(runtime).sqlite_path).watch_for(_FOLDER)
            assert saved is not None
            self.assertFalse(saved.active)

    def test_starts_worker_only_after_http_guards_and_drive_watch_then_closes_owned_watch(self) -> None:
        with TemporaryDirectory(prefix="slack-window-") as root:
            settings = Settings(Path(root), port=0)
            store = DriveStore(settings.sqlite_path)
            drive = FakeDrive()
            feed = DriveFeed(store, drive, _FOLDER)
            intake = SlackIntake(_SETTINGS, store, FakeSlack())
            stop = Event()
            seen: list[str] = []

            @contextmanager
            def simulate_tunnel() -> Iterator[None]:
                seen.append("tunnel open")
                try:
                    yield
                finally:
                    watch = store.watch_for(_FOLDER)
                    assert watch is not None
                    self.assertFalse(watch.active)
                    seen.append("tunnel closed")

            @contextmanager
            def workers() -> Iterator[None]:
                watch = store.watch_for(_FOLDER)
                assert watch is not None and watch.active
                seen.append("worker ready")
                yield
                seen.append("worker closed")

            def status(text: str) -> None:
                if text.startswith("준비 완료"):
                    stop.set()

            with create_server(settings, intake, drive_feed=feed, identity="fixture-identity") as endpoint:
                # 공개 TLS 전송만 루프백으로 대체하고 실제 콜백 수신기·401 경계는 그대로 쓴다.
                with (patch("jeonggi_workflow.window_lifecycle.HTTPSConnection",
                            side_effect=lambda host, timeout: http.client.HTTPConnection("127.0.0.1", endpoint.server_port, timeout=timeout)),
                      patch.object(drive, "stop_watch", wraps=drive.stop_watch) as drive_stop):
                    run_window(endpoint, feed, _URL, "fixture-identity", stop, status,
                               tunnel=simulate_tunnel(), workers=workers())
                    drive_stop.assert_called_once_with(drive.channel_id, drive.resource_id)
            self.assertEqual(seen, ["tunnel open", "worker ready", "worker closed", "tunnel closed"])

    def test_foreign_https_healthy_response_does_not_register_or_stop_drive_watch(self) -> None:
        with TemporaryDirectory(prefix="slack-window-") as root:
            settings = Settings(Path(root), port=0)
            store = DriveStore(settings.sqlite_path)
            drive = FakeDrive()
            feed = DriveFeed(store, drive, _FOLDER)
            stop = Event()
            with create_server(settings, identity="not-our-process") as endpoint:
                with (patch.object(stop, "wait", return_value=False),
                      patch("jeonggi_workflow.window_lifecycle.HTTPSConnection",
                            side_effect=lambda host, timeout: http.client.HTTPConnection("127.0.0.1", endpoint.server_port, timeout=timeout)),
                      patch.object(drive, "stop_watch", wraps=drive.stop_watch) as drive_stop,
                      self.assertRaises(WindowError)):
                    run_window(endpoint, feed, _URL, "fixture-identity", stop, lambda text: None,
                               tunnel=nullcontext(), workers=nullcontext())
                drive_stop.assert_not_called()
            self.assertEqual(drive.watch_cursors, [])

    def test_does_not_stop_some_other_windows_watch(self) -> None:
        with TemporaryDirectory(prefix="slack-window-") as root:
            store = DriveStore(Path(root) / "state.sqlite3")
            api = FakeDrive()
            feed = DriveFeed(store, api, _FOLDER)
            old = feed.register_watch(_URL)
            feed.stop_watch(expected=old)
            current = feed.register_watch(_URL)
            with patch.object(api, "stop_watch", wraps=api.stop_watch) as drive_stop:
                with self.assertRaises(DriveRequestError):
                    feed.stop_watch(expected=old)
                drive_stop.assert_not_called()
            self.assertEqual(store.watch_for(_FOLDER), current)

    def test_config_offers_samples_and_publishing_only_when_requested(self) -> None:
        with TemporaryDirectory(prefix="slack-window-") as root:
            base = Path(root)
            (base / ".env").touch()
            exe = base / "tool.exe"
            exe.touch()
            file = base / "model.toml"
            file.touch()
            conf = base / "launch.toml"
            values = {"project_dir": str(base), "public_origin": "https://sandbox.example.invalid", "ngrok_exe": str(exe),
                      "cohere_python": str(exe), "cohere_model": str(base), "diarizen_root": str(base),
                      "diarizen_image": "fixture:1", "llm_profile_file": str(file), "llm": "fixture"}
            conf.write_text("\n".join(f"{key} = {json.dumps(value)}" for key, value in values.items()), encoding="utf-8")
            config = load_config(conf)
            self.assertIn("--slack-review", config.arguments)
            self.assertNotIn("--slack-review-samples", config.arguments)
            self.assertNotIn("--slack-notion-env", config.arguments)
            (base / ".git").mkdir()
            with self.assertRaisesRegex(WindowError, "저장소 밖"):
                load_config(conf)

    def test_config_references_existing_approved_env_without_copying_into_runtime(self) -> None:
        with TemporaryDirectory(prefix="slack-window-") as root:
            base = Path(root)
            project = base / "runtime"
            project.mkdir()
            env = base / ".env"
            env.touch()
            path = base / "launch.toml"
            exe = base / "tool.exe"
            exe.touch()
            values = {"project_dir": str(project), "intake_env": str(env), "public_origin": "https://sandbox.example.invalid",
                      "ngrok_exe": str(exe), "cohere_python": str(exe), "cohere_model": str(base), "diarizen_root": str(base),
                      "diarizen_image": "fixture:1", "llm_profile_file": str(exe), "llm": "fixture"}

            def configure() -> None:
                path.write_text("\n".join(f"{key} = {json.dumps(value)}" for key, value in values.items()), encoding="utf-8")

            configure()
            args = load_config(path).arguments
            self.assertEqual(args[args.index("--intake-env") + 1], str(env.resolve()))
            self.assertFalse((project / ".env").exists())
            values["intake_env"] = str(exe)
            configure()
            with self.assertRaisesRegex(WindowError, r"\.env"):
                load_config(path)
