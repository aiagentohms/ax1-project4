"""같은 저장소의 시험 이력을 원본 프로젝트에 실행별로 보관한다."""
from dataclasses import dataclass
from datetime import UTC, datetime
from html import escape
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile
from typing import Literal
from urllib.parse import quote
from uuid import uuid4


Suite = Literal["unit", "llm"]
MAX_TEST_NAME_LENGTH = 44
_TEST_NAME = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")


def git_value(project: Path, *arguments: str) -> str | None:
    try:
        result = subprocess.run(["git", "-C", str(project), *arguments], capture_output=True, encoding="utf-8",
                                errors="replace", timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def resolve_history(project: Path) -> Path:
    primary = project.resolve()
    value = git_value(primary, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if value:
        common = Path(value)
        if common.is_absolute() and common.name == ".git" and (common.parent / "members/jeonggi").is_dir():
            primary = common.parent.resolve()
    directory = (primary / "members/jeonggi/.runtime/test-history").resolve()
    if not directory.is_relative_to(primary):
        raise RuntimeError("history_outside_project")
    return directory


def write_json(path: Path, content: dict[str, object]) -> None:
    # 새 보고서만 원자적으로 반영해 테스트가 중단되어도 반쪽 JSON은 남기지 않는다.
    temporary = path.with_suffix(".tmp")
    with temporary.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(content, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    temporary.replace(path)


def history_folder_name(name: str, started: datetime, suffix: str) -> str:
    if not _TEST_NAME.fullmatch(name) or len(name) > MAX_TEST_NAME_LENGTH:
        raise ValueError("시험 이름은 영문·숫자·하이픈으로 44자 이하로 지정하세요.")
    if started.utcoffset() is None or re.fullmatch(r"[a-z0-9]{1,16}", suffix) is None:
        raise ValueError("invalid_history_timestamp_or_suffix")
    return f"{name}--{started.astimezone(UTC):%Y%m%d-%H%M%SZ}-{suffix}"


@dataclass(frozen=True)
class HistoryEntry:
    directory: Path
    record: dict[str, object]

    @property
    def title(self) -> str:
        fallback = self.directory.name.split("--", 1)[0]
        return str(self.record.get("title") or fallback)

    @property
    def status(self) -> str:
        return str(self.record.get("status") or "UNREADABLE")


def history_entries(history: Path) -> list[HistoryEntry]:
    history = history.resolve()
    entries: list[HistoryEntry] = []
    for manifest in history.glob("*/run.json"):
        if manifest.resolve() != manifest:
            continue
        try:
            value = json.loads(manifest.read_bytes())
        except (OSError, ValueError):
            value = None
        entries.append(HistoryEntry(manifest.parent, value if isinstance(value, dict) else {}))
    return sorted(entries, key=lambda entry: (str(entry.record.get("started_at") or ""), entry.directory.name), reverse=True)


def find_run_directory(history: Path, run_id: str) -> Path:
    matches = [entry.directory for entry in history_entries(history) if entry.record.get("run_id") == run_id]
    if not matches:
        raise FileNotFoundError(f"test_run_not_found: {run_id}")
    if len(matches) != 1:
        raise ValueError(f"ambiguous_test_run_id: {run_id}")
    return matches[0]


def _cell(text: object) -> str:
    return escape(" ".join(str(text).split())).replace("|", "&#124;").replace("[", "&#91;").replace("]", "&#93;")


def _index_text(entries: list[HistoryEntry]) -> str:
    lines = ["# 테스트 이력", "", "<!-- 자동 생성: qa_cli index -->", "",
             "최근 실행부터 표시합니다. 시각은 UTC입니다. 진단 완료는 모델 품질 통과를 뜻하지 않습니다.", "",
             "| 테스트 | 시작 시각 (UTC) | 실행 상태 | 산출물 |", "| --- | --- | --- | --- |"]
    for entry in entries:
        prefix = "./" + quote(entry.directory.name, safe="")
        links = []
        for target, label in (("findings.md", "진단 문서"), ("report.json", "비교 보고서"),
                              ("console.log", "회귀 로그"), ("worker.log", "엔진 로그"), ("run.json", "실행 정보")):
            file = entry.directory / target
            if file.is_file() and file.resolve() == file:
                links.append(f"[{label}]({prefix}/{target})")
        status = entry.status
        details = entry.record.get("details")
        if status == "PASSED" and isinstance(details, dict) and details.get("diagnostic_only") is True:
            status += " (진단 완료)"
        started = str(entry.record.get("started_at") or "—").removesuffix("+00:00").replace("T", " ")
        lines.append(f"| {_cell(entry.title)} | {_cell(started)} | {_cell(status)} | {' · '.join(links) or '—'} |")
    return "\n".join(lines) + "\n"


def refresh_index(history: Path) -> Path:
    history.mkdir(parents=True, exist_ok=True)
    target = history / "README.md"
    # 원본 이력은 각 run.json이다. 실행이 겹쳐 목록이 바뀌면 다시 읽어 반영한다.
    for _ in range(4):
        snapshot = history_entries(history)
        staged = None
        try:
            with NamedTemporaryFile(mode="w", dir=history, prefix=".index-", suffix=".tmp", encoding="utf-8",
                                    newline="\n", delete=False) as stream:
                staged = Path(stream.name)
                stream.write(_index_text(snapshot))
            staged.replace(target)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)
        if snapshot == history_entries(history):
            return target
    raise OSError("index_changed_during_refresh")


def _try_refresh_index(history: Path) -> None:
    try:
        refresh_index(history)
    except OSError:
        print("실행 기록은 보존했습니다. 이력 README 갱신이 지연되면 qa_cli index로 다시 생성하세요.", file=sys.stderr)


@dataclass
class QaRun:
    directory: Path
    record: dict[str, object]

    @property
    def manifest(self) -> Path:
        return self.directory / "run.json"

    @property
    def run_id(self) -> str:
        return str(self.record["run_id"])

    @classmethod
    def start(cls, project: Path, kind: Suite, *, name: str | None = None, title: str | None = None) -> "QaRun":
        started = datetime.now(UTC)
        token = uuid4().hex
        suffix, key = token[:8], f"qa-{token[:16]}"
        name = name if name is not None else ("unit-regression" if kind == "unit" else "llm-extraction")
        folder_name = history_folder_name(name, started, suffix)
        directory = resolve_history(project) / folder_name
        directory.mkdir(parents=True, exist_ok=False)
        status = git_value(project, "status", "--porcelain", "--untracked-files=normal", "--", ".", ":(exclude)members/jeonggi/.runtime")
        record: dict[str, object] = {
            "run_id": key, "kind": kind, "test_name": name, "title": title, "status": "RUNNING", "exit_code": None,
            "started_at": started.isoformat(), "finished_at": None,
            "branch": git_value(project, "branch", "--show-current"),
            "commit": git_value(project, "rev-parse", "HEAD"),
            "worktree_dirty": bool(status) if status is not None else None,
        }
        run = cls(directory, record)
        write_json(run.manifest, record)
        _try_refresh_index(directory.parent)
        return run

    def finish(self, exit_code: int, details: dict[str, object]) -> None:
        if self.record["status"] != "RUNNING":
            raise RuntimeError("history_already_finished")
        self.record = {**self.record, "status": "PASSED" if exit_code == 0 else "INTERRUPTED" if exit_code == 130 else "FAILED",
                       "exit_code": exit_code, "finished_at": datetime.now(UTC).isoformat(), "details": details}
        write_json(self.manifest, self.record)
        _try_refresh_index(self.directory.parent)
