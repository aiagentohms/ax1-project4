"""최종용 전사본 27회(9개 × 3회)나 녹음 33회(11개 × 3회)를 돌린다 (CONVENTION C6).

    python -m hyeongu.evaluation.final
    python -m hyeongu.evaluation.final --audio 녹음폴더    (M1.m4a처럼 이름이 회의 ID)

결과 파일이 있는 회차는 건너뛰므로, 도중에 멈추면 다시 실행한다.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from hyeongu import ROOT
from hyeongu.cli import run
from hyeongu.core.config import settings
from hyeongu.evaluation.audio import find_recording
from hyeongu.evaluation.result import Mode, git_commit, result_path

# M2와 M3은 전사본이 M1과 같아 녹음으로만 돌린다
MEETINGS = ("S1", "S2", "M1", "M4", "M5", "M6", "M7", "L1", "L2")
AUDIO_MEETINGS = ("S1", "S2", "M1", "M2", "M3", "M4", "M5", "M6", "M7", "L1", "L2")
TRIALS = (1, 2, 3)


def require_same_version(mode: Mode) -> None:
    """같은 방식의 결과가 모두 같은 코드로 나온 결과가 되게 한다. 아니면 시작하지 않는다."""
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

    for path in existing(mode):
        made_with = json.loads(path.read_text(encoding="utf-8"))["run"]["workflow_version"]
        if made_with != commit:
            raise SystemExit(f"{path.name}은 다른 커밋({made_with})의 결과입니다. 지금은 {commit}입니다.")


def existing(mode: Mode) -> list[Path]:
    meetings = AUDIO_MEETINGS if mode == "audio" else MEETINGS
    paths = [result_path(meeting_id, trial, mode) for trial in TRIALS for meeting_id in meetings]

    return [path for path in paths if path.exists()]


def main() -> None:
    parser = argparse.ArgumentParser(prog="hyeongu.evaluation.final")
    parser.add_argument("--audio", type=Path, help="최종용 녹음 11개가 있는 폴더")
    folder = parser.parse_args().audio
    mode: Mode = "audio" if folder else "transcript"
    require_same_version(mode)

    try:  # 하나라도 없으면 시작하기 전에 멈춘다
        recordings = {m: find_recording(folder, m) for m in AUDIO_MEETINGS} if folder else {}
    except (OSError, ValueError) as e:
        raise SystemExit(f"실패: {e}")

    print(
        f"모델 {settings.openai_model}, 제한 시간 {settings.openai_timeout:.0f}초, "
        f"최대 {settings.max_attempts}번 시도, 커밋 {git_commit()}",
        flush=True,
    )
    broken = []

    # 동시에 돌리면 요청 제한에 걸린 대기가 처리 시간에 섞이므로 하나씩 돌린다
    for trial in TRIALS:
        for meeting_id in recordings or MEETINGS:
            name = f"{meeting_id} r{trial}"

            if result_path(meeting_id, trial, mode).exists():
                print(f"{name}: 결과가 있어 건너뜀", flush=True)
                continue

            try:
                path = run(meeting_id, trial, audio=recordings.get(meeting_id))
            except Exception as e:  # 결과 파일이 없으므로 다시 실행하면 이 회차만 돈다
                broken.append(name)
                print(f"{name}: 결과 없음. {type(e).__name__}: {e}", flush=True)
                continue

            print(f"{name}: {summary(path)}", flush=True)

    files = [str(path) for path in existing(mode)]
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
