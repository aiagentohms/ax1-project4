"""관측 환경의 로컬 전용 설정을 오프라인에서 검증한다."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from jeonggi_workflow.langfuse_local import initialize, COMPOSE


class LocalStackTests(unittest.TestCase):
    def test_private_configuration_is_stable(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            initialize(path)
            original = path.read_bytes()
            initialize(path)
            self.assertTrue(path.read_bytes() == original)
            values = [line.split(b"=", 1)[1] for line in original.splitlines()]
            self.assertEqual(len(set(values)), 7)
            self.assertTrue(all(len(v) == 64 for v in values))

    def test_exposure(self) -> None:
        spec = COMPOSE.read_text(encoding="utf-8")
        self.assertEqual(spec.count("ports:"), 1)
        self.assertIn("127.0.0.1:3000:3000", spec)
        self.assertIn('TELEMETRY_ENABLED: "false"', spec)
        self.assertNotIn("CHANGEME", spec)
