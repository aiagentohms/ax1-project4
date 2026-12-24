"""멤버 구현의 실행 경계와 도구 출력 검증을 고정한다."""
import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from jeonggi_workflow.integrations.local_speech.backend import LocalSpeechBackend, LocalSpeechConfig
from jeonggi_workflow.workflow.speech import SpeechError, StageTrace


class LocalAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.config = LocalSpeechConfig(
            cohere_python=Path("python"), cohere_model=self.root / "asr-model",
            diarizen_root=self.root / "diarizen-assets", diarizen_image="local/fixture:1",
            ffmpeg="ffmpeg", docker="docker", language="ko", model_timeout=17,
        )
        self.backend = LocalSpeechBackend(self.config)
        self.trace = StageTrace("fixture", "a" * 64, lambda _: None)

    def test_backend_uses_repo_owned_workers_and_local_image(self) -> None:
        calls = []
        image = "sha256:" + "0" * 64

        def call(args, *, timeout, **kwargs):
            parts = [str(item) for item in args]
            calls.append((parts, timeout, kwargs))
            if "image" in parts:
                return subprocess.CompletedProcess(args, 0, stdout=image + "\n")
            if "run" in parts and "--gpus" in parts:
                (self.root / "diarization" / "turns.json").write_text(json.dumps({
                    "turns": [{"start_ms": 60, "end_ms": 400, "speaker": "Speaker 1"}],
                }), encoding="utf-8")
            if any(part.endswith("cohere_worker.py") for part in parts):
                (self.root / "asr.json").write_text(json.dumps({"chunks": [{
                    "start_ms": 0, "end_ms": 1000, "text": "테스트",
                    "words": [{"start_ms": 120, "end_ms": 280, "text": "테스트"}],
                }]}), encoding="utf-8")
            return subprocess.CompletedProcess(args, 0)

        with patch.object(self.backend, "_prepare", return_value=1000), patch(
            "jeonggi_workflow.integrations.local_speech.backend.subprocess.run", side_effect=call,
        ):
            result = self.backend.produce(self.root / "audio.wav", self.root, self.trace)
        self.assertEqual(len(calls), 3)
        asr, inspect, diarize = [entry[0] for entry in calls]
        self.assertEqual(result.segments[0].speaker, "Speaker 1")
        self.assertEqual(result.segments[0].start_ms, 120)
        worker = Path(next(part for part in asr if part.endswith("cohere_worker.py")))
        self.assertEqual(worker.parent.name, "local_speech")
        self.assertIn("--language", asr)
        self.assertIn("local/fixture:1", inspect)
        self.assertIn(image, diarize)
        self.assertIn("--network=none", diarize)
        self.assertIn("--pull=never", diarize)
        self.assertIn("--rm", diarize)
        self.assertFalse(any("SubRosa" in part for call_args, _, _ in calls for part in call_args))
        self.assertTrue(all(not kwargs.get("shell", False) for _, _, kwargs in calls))
        self.assertTrue(any("diarizen_worker.py" in arg and "readonly" in arg for arg in diarize))
        # Windows에서는 Torch 캐시 경로 계산이 제거한 사용자 환경 변수에 의존하지 않아야 한다.
        worker_env = calls[0][2]["env"]
        self.assertEqual(Path(worker_env["TORCHINDUCTOR_CACHE_DIR"]).parent, self.root)
        self.assertEqual(worker_env["HF_HUB_OFFLINE"], "1")
        self.assertEqual(calls[-1][1], 17)

    def test_invalid_asr_output_stops_before_diarization(self) -> None:
        with patch.object(self.backend, "_prepare", return_value=1000), patch(
            "jeonggi_workflow.integrations.local_speech.backend.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0),
        ) as run:
            (self.root / "asr.json").write_text(json.dumps({"chunks": [{
                "start_ms": False, "end_ms": 350, "text": "텍스트", "words": [],
            }]}), encoding="utf-8")
            with self.assertRaisesRegex(SpeechError, "invalid_asr_output"):
                self.backend.produce(self.root / "audio.wav", self.root, self.trace)
        self.assertEqual(run.call_count, 1)

    def test_diarization_timeout_attempts_cleanup_of_only_its_container(self) -> None:
        def call(args, *, timeout, **kwargs):
            if "image" in args:
                return subprocess.CompletedProcess(args, 0, stdout="sha256:" + "a" * 64)
            if "run" in args:
                raise subprocess.TimeoutExpired(args, timeout)
            return subprocess.CompletedProcess(args, 0)

        with patch("jeonggi_workflow.integrations.local_speech.backend.subprocess.run", side_effect=call) as run:
            with self.assertRaisesRegex(SpeechError, "timeout"):
                self.backend._diarize(self.root / "audio.wav", self.root, 1000)
        commands = [entry.args[0] for entry in run.call_args_list]
        name = commands[1][commands[1].index("--name") + 1]
        self.assertEqual(commands[2][-3:], ["rm", "-f", name])


if __name__ == "__main__":
    unittest.main()
