"""관리형 Basalt의 모델 준비·종료와 외부 리스너 분리를 검증한다."""
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from jeonggi_workflow.integrations.llm import basalt_process
from jeonggi_workflow.workflow.extract_contract import ExtractionError, ModelIdentity, ModelProfile


class BasaltLauncherTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory(prefix="test-basalt-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.executable, self.pack = root / "basalt.exe", root / "model.basalt"
        self.executable.touch()
        self.pack.write_bytes(b"synthetic pack")
        self.work = root / "work"
        self.listener = socket.socket()
        self.addCleanup(self.listener.close)
        self.listener.bind(("127.0.0.1", 0))
        port = self.listener.getsockname()[1]
        self.profile = ModelProfile(alias="gemma31", runtime="basalt", model_id="google/gemma-4-31B-it",
                                    base_url=f"http://127.0.0.1:{port}", context_tokens=16384,
                                    output_tokens=8192, temperature=0.0, think=False)
        self.launcher = basalt_process.BasaltLauncher(self.profile, self.executable, self.pack, self.work)

    def test_occupied_port_is_neither_reused_nor_terminated(self) -> None:
        self.listener.listen()
        with patch.object(basalt_process.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(ExtractionError, "basalt_port_in_use"), self.launcher.running():
                self.fail("해당 리스너는 이 작업 소유가 아니다.")
        popen.assert_not_called()
        self.assertFalse(self.work.exists())

    def test_load_then_release_only_the_spawned_process(self) -> None:
        process = Mock()
        process.poll.return_value = None
        self.launcher._probe = Mock()
        self.launcher._probe.resolve.side_effect = [ExtractionError("basalt_starting"),
                                                     ExtractionError("basalt_model_unavailable"),
                                                     ModelIdentity("basalt-local", self.profile.model_id)]
        with (patch.object(basalt_process.subprocess, "Popen", return_value=process) as popen,
              patch.object(basalt_process, "sleep"), patch.dict(basalt_process.os.environ, {"SLACK_BOT_TOKEN": "fixture"})):
            self.assertFalse(self.work.exists())
            with self.launcher.running():
                self.assertEqual(self.launcher._probe.resolve.call_count, 3)
                process.terminate.assert_not_called()
        command, = popen.call_args.args
        self.assertEqual(command[:3], [str(self.executable.resolve()), "serve", str(self.pack.resolve())])
        for flag, expected in (("--host", "127.0.0.1"), ("--port", str(self.launcher.port)),
                               ("--alias", self.profile.model_id), ("--max-context", "16384"), ("--kv", "fp8"),
                               ("--totals-file", "none"), ("--max-running", "1")):
            self.assertEqual(command[command.index(flag) + 1], expected)
        self.assertNotIn("SLACK_BOT_TOKEN", popen.call_args.kwargs["env"])
        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=12)
        self.assertEqual(list(self.work.iterdir()), [])

    def test_start_timeout_does_not_yield_and_cleans_up(self) -> None:
        process = Mock()
        process.poll.return_value = None
        with (patch.object(basalt_process.subprocess, "Popen", return_value=process),
              patch.object(basalt_process, "_START_SECONDS", 0),
              self.assertRaisesRegex(ExtractionError, "basalt_start_timeout"), self.launcher.running()):
            self.fail("모델이 로드되지 않았다.")
        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=12)

    def test_cleanup_escalates_once_if_owned_process_is_slow(self) -> None:
        process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("fixture", 12), 0]
        with (patch.object(basalt_process.subprocess, "Popen", return_value=process),
              patch.object(self.launcher, "_wait_loaded")):
            with self.assertRaisesRegex(ExtractionError, "fixture_invalid_draft"), self.launcher.running():
                raise ExtractionError("fixture_invalid_draft")
        process.terminate.assert_called_once_with()
        process.kill.assert_called_once_with()
        self.assertEqual([call.kwargs["timeout"] for call in process.wait.call_args_list], [12, 4])
