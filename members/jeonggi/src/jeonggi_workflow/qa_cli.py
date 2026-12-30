"""회귀 시험과 오프라인 연습 모델 비교를 실행 단위로 보관한다."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

from .storage.qa_history import MAX_TEST_NAME_LENGTH, QaRun, history_entries, refresh_index, resolve_history


_ENV_NAMES = ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL",
              "LOCALAPPDATA", "USERPROFILE", "CUDA_PATH", "LD_LIBRARY_PATH", "VIRTUAL_ENV")


def test_environment() -> dict[str, str]:
    env = {name: os.environ[name] for name in _ENV_NAMES if name in os.environ}
    env.update(PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    return env


def run_unit_suite(project: Path, run: QaRun, *, timeout: int = 180) -> int:
    env = {**test_environment(), "PYTHONPATH": str(project / "members/jeonggi/src")}
    detail: dict[str, object] = {"console": "console.log", "fixture_only": True}
    with (run.directory / "console.log").open("xb") as console:
        try:
            completed = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "members/jeonggi/tests", "-v"],
                                       stdout=console, stderr=subprocess.STDOUT, env=env, cwd=project, timeout=timeout, check=False)
            code = completed.returncode
        except subprocess.TimeoutExpired:
            console.write(b"\nTest suite timed out.\n")
            code = 124
        except KeyboardInterrupt:
            console.write(b"\nTest suite interrupted.\n")
            code = 130
        except OSError:
            console.write(b"\nCould not start the test runner.\n")
            code = 2
    run.finish(code, detail)
    return code


def list_runs(project: Path, limit: int) -> None:
    history = resolve_history(project)
    print(history)
    for entry in history_entries(history)[:limit]:
        print(f"{entry.directory.name}\t{entry.status}\t{entry.record.get('kind', '—')}\t{entry.title}")


def _comparison_name(case: str, trial: int, aliases: list[str], label: str | None) -> str:
    prefix, tail = f"{case}-", f"-transcript-r{trial}"
    budget = MAX_TEST_NAME_LENGTH - len(prefix) - len(tail)
    if label is not None:
        if len(label) > budget or not re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", label):
            raise ValueError(f"LLM 시험 별칭은 영문·숫자·하이픈으로 {budget}자 이하로 지정하세요.")
        return f"{prefix}{label}{tail}"
    shortened = re.sub(r"[-_]+", "-", "-".join(aliases))[:budget].rstrip("-")
    return f"{prefix}{shortened}{tail}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="프로젝트의 로컬 테스트 이력을 보관합니다.")
    commands = parser.add_subparsers(dest="suite", required=True)
    unit = commands.add_parser("unit", help="합성 회귀 테스트와 콘솔 출력 보관")
    unit.add_argument("--label", help="기본 regression 대신 사용할 시험 이름 (예: history-index-regression)")
    llm = commands.add_parser("llm", help="실제 로컬 모델과 연습 대본으로 추출 시험")
    llm.add_argument("--case", choices=("P1", "P2"), default="P1")
    llm.add_argument("--trial", type=int, choices=(1, 2, 3), default=1)
    llm.add_argument("--model-python", required=True, type=Path)
    llm.add_argument("--model", required=True, action="append", nargs=2, metavar=("별칭", "가중치폴더"))
    llm.add_argument("--label", help="모델 별칭 목록 대신 이름에 표시할 시험 목적 (예: kanana-prompt-ab)")
    listing = commands.add_parser("list", help="실행 이력과 종료 상태 조회")
    listing.add_argument("--limit", type=int, default=20)
    commands.add_parser("index", help="현재 이력으로 README 링크 목록 다시 생성")
    args = parser.parse_args(argv)
    project = Path.cwd().resolve()
    if not (project / "members/jeonggi/tests").is_dir():
        parser.error("저장소 루트에서 실행하세요.")
    if args.suite == "index":
        try:
            print(refresh_index(resolve_history(project)))
        except OSError:
            parser.exit(2, "이력 README를 갱신하지 못했습니다. 파일을 닫은 뒤 다시 실행하세요.\n")
        return 0
    if args.suite == "list":
        if not 1 <= args.limit <= 100:
            parser.error("--limit은 1~100이어야 합니다.")
        list_runs(project, args.limit)
        return 0
    if args.suite == "unit":
        try:
            name = None if args.label is None else f"unit-{args.label}"
            run = QaRun.start(project, "unit", name=name)
        except ValueError as error:
            parser.error(str(error))
        print(run.directory, flush=True)
        return run_unit_suite(project, run)
    aliases = [alias for alias, _ in args.model]
    if len(aliases) != len(set(aliases)) or any(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", name) is None for name in aliases):
        parser.error("모델 별칭은 중복되지 않는 소문자·숫자·하이픈·밑줄로 지정하세요.")
    from .qa_llm import run_local_comparison

    models = [(name, Path(folder).expanduser().resolve()) for name, folder in args.model]
    try:
        name = _comparison_name(args.case, args.trial, aliases, args.label)
        model_label = " · ".join(aliases)
        title = f"{args.case} 전사본 r{args.trial} — {model_label}"
        if args.label:
            title += f" — {args.label}"
        run = QaRun.start(project, "llm", name=name, title=title)
    except ValueError as error:
        parser.error(str(error))
    print(run.directory, flush=True)
    try:
        code, details = run_local_comparison(project, run, args.case, args.trial, args.model_python.expanduser().resolve(),
                                             models, test_environment())
    except KeyboardInterrupt:
        code, details = 130, {"case": args.case, "error": "interrupted"}
    except Exception as exc:
        # 시험 입력이나 모델 응답을 실행 요약에 복제하지 않는다.
        code, details = 2, {"case": args.case, "error": type(exc).__name__}
    run.finish(code, details)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
