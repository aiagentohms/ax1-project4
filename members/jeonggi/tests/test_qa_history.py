"""검증 결과가 worktree, 실패, 재실행에 관계없이 보존되는지 확인한다."""
from contextlib import chdir, closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jeonggi_workflow.qa_cli import main, run_unit_suite, test_environment as qa_environment
from jeonggi_workflow.qa_llm import LocalTestBackend, run_local_comparison
from jeonggi_workflow.storage.qa_history import QaRun, find_run_directory, refresh_index, resolve_history
from jeonggi_workflow.workflow.extract_contract import Completion, ModelIdentity


class QaHistoryTest(unittest.TestCase):
    def setUp(self) -> None:
        sandbox = TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name).resolve() / "project"
        self.member = self.root / "members" / "jeonggi"
        self.member.mkdir(parents=True)

    def test_linked_worktree_uses_primary_project_history(self) -> None:
        linked = self.root.parent / "linked"
        linked.mkdir()
        with patch("jeonggi_workflow.storage.qa_history.git_value", return_value=str(self.root / ".git")):
            self.assertEqual(resolve_history(linked), self.member / ".runtime" / "test-history")

    def test_runs_keep_separate_reports_and_an_inflight_manifest(self) -> None:
        with patch("jeonggi_workflow.storage.qa_history.git_value", return_value=None):
            first, second = QaRun.start(self.root, "unit"), QaRun.start(self.root, "unit")
        self.assertNotEqual(first.directory, second.directory)
        self.assertEqual(json.loads(first.manifest.read_text(encoding="utf-8"))["status"], "RUNNING")
        first.finish(1, {"note": "fixture"})
        second.finish(0, {})
        contents = first.manifest.read_bytes()
        with self.assertRaises(RuntimeError):
            first.finish(0, {})
        self.assertEqual(first.manifest.read_bytes(), contents)
        self.assertEqual(json.loads(contents)["exit_code"], 1)
        self.assertEqual(json.loads(second.manifest.read_bytes())["status"], "PASSED")

    def test_index_updates_using_current_paths_but_retains_original_run_id(self) -> None:
        with patch("jeonggi_workflow.storage.qa_history.git_value", return_value=None):
            unit = QaRun.start(self.root, "unit")
            llm = QaRun.start(self.root, "llm", name="P1-kanana-evidence", title="P1 카나나 | 근거 진단")
        self.assertRegex(unit.directory.name, r"^unit-regression--\d{8}-\d{6}Z-[0-9a-f]{8}$")
        self.assertRegex(llm.directory.name, r"^P1-kanana-evidence--\d{8}-\d{6}Z-[0-9a-f]{8}$")
        self.assertNotEqual(llm.run_id, llm.directory.name)
        index = llm.directory.parent / "README.md"
        self.assertIn("RUNNING", index.read_text(encoding="utf-8"))
        (llm.directory / "findings.md").write_text("합성 진단", encoding="utf-8")
        (llm.directory / "report.json").write_text("{}", encoding="utf-8")
        llm.finish(0, {"diagnostic_only": True})
        unit.finish(1, {})
        text = index.read_text(encoding="utf-8")
        self.assertIn("P1 카나나 &#124; 근거 진단", text)
        self.assertIn("PASSED (진단 완료)", text)
        self.assertIn("FAILED", text)
        self.assertIn(f"./{llm.directory.name}/findings.md", text)
        self.assertIn(f"./{llm.directory.name}/report.json", text)
        self.assertNotIn("/console.log", text)
        self.assertLess(text.index(llm.directory.name), text.index(unit.directory.name))
        manifest = llm.manifest.read_bytes()
        renamed = llm.directory.with_name("renamed-diagnostic--20261224-033313Z-abcd1234")
        llm.directory.rename(renamed)
        refresh_index(index.parent)
        self.assertEqual(find_run_directory(index.parent, llm.run_id), renamed)
        self.assertEqual((renamed / "run.json").read_bytes(), manifest)
        changed = index.read_text(encoding="utf-8")
        self.assertIn(f"./{renamed.name}/findings.md", changed)
        self.assertNotIn(f"./{llm.directory.name}/", changed)

    def test_folder_label_cannot_escape_test_history(self) -> None:
        with self.assertRaises(ValueError):
            QaRun.start(self.root, "llm", name="../outside")
        self.assertFalse((self.member / ".runtime").exists())

    def test_llm_cli_names_comparison_using_practice_case_models_and_trial(self) -> None:
        (self.member / "tests").mkdir()
        with chdir(self.root), redirect_stdout(StringIO()), \
                patch("jeonggi_workflow.storage.qa_history.git_value", return_value=None), \
                patch("jeonggi_workflow.qa_llm.run_local_comparison", return_value=(2, {"case": "P1"})) as run:
            self.assertEqual(main(["llm", "--case", "P1", "--trial", "2", "--model-python", "placeholder",
                                   "--model", "exaone", "local-exaone", "--model", "kanana", "local-kanana"]), 2)
            self.assertEqual(main(["llm", "--case", "P1", "--model-python", "placeholder", "--label", "kanana-prompt-ab",
                                   "--model", "kanana", "local-kanana"]), 2)
        names = [call.args[1].directory.name for call in run.call_args_list]
        self.assertTrue(names[0].startswith("P1-exaone-kanana-transcript-r2--"))
        self.assertTrue(names[1].startswith("P1-kanana-prompt-ab-transcript-r1--"))
        index = (resolve_history(self.root) / "README.md").read_text(encoding="utf-8")
        self.assertTrue(all(f"./{name}/run.json" in index for name in names))

    def test_llm_audit_and_output_use_the_stable_id_not_the_display_name(self) -> None:
        def fixture_completion(backend: LocalTestBackend, *_: object) -> Completion:
            backend.calls += 1
            return Completion(content='{"action_items":[],"decisions":[],"open_items":[]}')

        project = Path(__file__).resolve().parents[3]
        with patch("jeonggi_workflow.storage.qa_history.git_value", return_value=None):
            run = QaRun.start(self.root, "llm", name="P1-fixture-id-check")
        with patch.object(LocalTestBackend, "resolve", return_value=ModelIdentity("fixture", "fixture")), \
                patch.object(LocalTestBackend, "complete", new=fixture_completion):
            code, details = run_local_comparison(project, run, "P1", 1, self.root / "python",
                                                 [("fixture", self.root / "fixture")], qa_environment())
        run.finish(code, details)
        report = json.loads((run.directory / "report.json").read_bytes())
        self.assertEqual(code, 0, report["models"])
        result = run.directory / report["models"][0]["result_path"]
        self.assertEqual(result.relative_to(run.directory).parts[1], run.run_id)
        self.assertEqual(json.loads(result.with_name("evidence.json").read_bytes())["run_id"], run.run_id)
        with closing(sqlite3.connect(run.directory / "audit.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT run_id FROM extraction_attempts").fetchall(), [(run.run_id,)])

    def test_suite_keeps_console_and_exit_status_when_a_test_fails(self) -> None:
        tests = self.member / "tests"
        tests.mkdir()
        (tests / "test_example.py").write_text(
            "import unittest\n"
            "class Example(unittest.TestCase):\n"
            "    def test_fixture(self):\n"
            "        print('fixture-output-kept')\n"
            "        self.fail('intentional-regression-fixture')\n", encoding="utf-8")
        with patch("jeonggi_workflow.storage.qa_history.git_value", return_value=None):
            run = QaRun.start(self.root, "unit")
        self.assertEqual(run_unit_suite(self.root, run, timeout=15), 1)
        stored = json.loads(run.manifest.read_text(encoding="utf-8"))
        self.assertEqual((stored["status"], stored["exit_code"]), ("FAILED", 1))
        output = (run.directory / "console.log").read_text(encoding="utf-8")
        self.assertIn("fixture-output-kept", output)
        self.assertIn("intentional-regression-fixture", output)

    def test_timeout_keeps_console_with_failure_status(self) -> None:
        with patch("jeonggi_workflow.storage.qa_history.git_value", return_value=None):
            run = QaRun.start(self.root, "unit")
        from subprocess import TimeoutExpired
        with patch("jeonggi_workflow.qa_cli.subprocess.run", side_effect=TimeoutExpired("unittest", 1)):
            self.assertEqual(run_unit_suite(self.root, run, timeout=1), 124)
        result = json.loads(run.manifest.read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "FAILED")
        self.assertTrue((run.directory / "console.log").is_file())
