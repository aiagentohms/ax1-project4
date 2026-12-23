"""최종용 전사본 27회(9개 × 3회)를 돌린다 (CONVENTION C6).

    python -m hyeongu.evaluation.final

결과 파일이 있는 회차는 건너뛰므로, 도중에 멈추면 다시 실행한다.
"""

import json
import subprocess
import sys
from pathlib import Path

from hyeongu import ROOT
from hyeongu.cli import run
from hyeongu.core.config import settings
from hyeongu.evaluation.result import git_commit, result_path

# M2와 M3은 전사본이 M1과 같아 녹음으로만 돌린다
MEETINGS = ("S1", "S2", "M1", "M4", "M5", "M6", "M7", "L1", "L2")
TRIALS = (1, 2, 3)


def require_same_version() -> None:
    """27개가 모두 같은 코드로 나온 결과가 되게 한다. 아니면 시작하지 않는다."""
    status = subprocess.run(
        ["git", "status", "--porcelain", "--", "members/hyeongu", "shared"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=True,
    )
    if status.stdout.strip():
        raise SystemExit(f"커밋하지 않은 변경이 있습니다.\n{status.stdout}")

    commit = git_commit()

    for path in existing():
        made_with = json.loads(path.read_text(encoding="utf-8"))["run"]["workflow_version"]
        if made_with != commit:
            raise SystemExit(f"{path.name}은 다른 커밋({made_with})의 결과입니다. 지금은 {commit}입니다.")


def existing() -> list[Path]:
    paths = [result_path(meeting_id, trial) for trial in TRIALS for meeting_id in MEETINGS]

    return [path for path in paths if path.exists()]


def main() -> None:
    require_same_version()
    print(
        f"모델 {settings.openai_model}, 제한 시간 {settings.openai_timeout:.0f}초, "
        f"최대 {settings.max_attempts}번 시도, 커밋 {git_commit()}",
        flush=True,
    )
    broken = []

    # 동시에 돌리면 요청 제한에 걸린 대기가 처리 시간에 섞이므로 하나씩 돌린다
    for trial in TRIALS:
        for meeting_id in MEETINGS:
            name = f"{meeting_id} r{trial}"

            if result_path(meeting_id, trial).exists():
                print(f"{name}: 결과가 있어 건너뜀", flush=True)
                continue

            try:
                path = run(meeting_id, trial)
            except Exception as e:  # 결과 파일이 없으므로 다시 실행하면 이 회차만 돈다
                broken.append(name)
                print(f"{name}: 결과 없음. {type(e).__name__}: {e}", flush=True)
                continue

            print(f"{name}: {summary(path)}", flush=True)

    files = [str(path) for path in existing()]
    checked = subprocess.run([sys.executable, "shared/tools/validate.py", *files], cwd=ROOT)

    if broken or checked.returncode != 0:
        raise SystemExit(f"결과가 없는 회차: {', '.join(broken) or '없음'}")


def summary(path: Path) -> str:
    result = json.loads(path.read_text(encoding="utf-8"))
    metrics = result["run"]["metrics"]
    counts = " / ".join(str(len(result[k])) for k in ("action_items", "decisions", "open_items"))
    status = result["run"]["final_status"] or "완료"

    return (
        f"{status}, 할 일/결정/미결 {counts}, {metrics['total_seconds']:.1f}초, "
        f"LLM {metrics['llm_calls']}번, ${metrics['cost_usd']:.6f}"
    )


if __name__ == "__main__":
    main()
