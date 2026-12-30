"""고정 설정으로 최종 전사본 9종×3회를 실행합니다. 정답 자료는 읽지 않습니다."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Literal

from .budget import metered
from .control import Store
from .workflow import MEMBER, ROOT, MODEL, Meeting, build_graph, load_api_key, openai_extractor

FINAL_IDS = ("S1", "S2", "M1", "M4", "M5", "M6", "M7", "L1", "L2")
MANIFEST = MEMBER / "docs" / "evaluation_freeze.json"


class FinalMeeting(Meeting):
    meeting_id: Literal["S1", "S2", "M1", "M4", "M5", "M6", "M7", "L1", "L2"]


def read_final(identity: str, root: Path = ROOT) -> tuple[Meeting, str]:
    if identity not in FINAL_IDS:
        raise ValueError("최종 전사본 평가는 지정된 9개 회의만 허용합니다.")
    folder = root / "shared" / "eval-set" / identity
    meeting = FinalMeeting.model_validate_json((folder / "input.json").read_text(encoding="utf-8"))
    if meeting.meeting_id != identity:
        raise ValueError("입력 회의 ID가 폴더와 다릅니다.")
    lines, active = [], False
    for raw in (folder / "script.md").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line == "## 대본":
            active = True
            continue
        if active and line.startswith("## "):
            break
        match = re.fullmatch(r"\[U\d+\]\s+(.+?:\s*.+)", line) if active else None
        if match:
            lines.append(match[1])
    if not lines:
        raise ValueError("전사본 대본이 비어 있습니다.")
    return meeting, "\n".join(lines)


def fingerprints(root: Path = ROOT) -> dict[str, str]:
    member = root / "members" / "myeongseok"
    files = [member / "src" / name for name in ("workflow.py", "prompt.txt", "budget.py", "final_eval.py")]
    files += [root / "shared" / "schemas" / "result.py"]
    files += [root / "shared" / "eval-set" / identity / name for identity in FINAL_IDS for name in ("input.json", "script.md")]
    return {str(path.relative_to(root)).replace("\\", "/"): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}


def freeze(path: Path = MANIFEST, root: Path = ROOT) -> None:
    data = {"model": MODEL, "effort": "medium", "max_output_tokens": 8000, "service_tier": "default",
            "trials": 3, "meetings": list(FINAL_IDS), "files": fingerprints(root),
            "frozen_at": datetime.now(timezone.utc).isoformat()}
    with path.open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def verify(path: Path = MANIFEST, root: Path = ROOT) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data["files"] != fingerprints(root) or data["model"] != MODEL:
        raise ValueError("고정 이후 추출 코드·프롬프트·입력이 바뀌었습니다. 최종 결과를 보고 설정을 바꾸지 마세요.")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", line_buffering=True)
    parser = argparse.ArgumentParser(description="설정 고정과 최종 전사본 평가")
    parser.add_argument("command", choices=["freeze", "check", "run"])
    parser.add_argument("--project", default="dispatch")
    parser.add_argument("--limit", type=int, default=27, choices=range(1, 28))
    args = parser.parse_args()
    try:
        if args.command == "freeze":
            freeze()
            print("추출 설정·입력 고정 완료. API 호출 없음.")
            return 0
        digest = verify()
        if args.command == "check":
            print("추출 설정 고정 검사 통과. API 호출 없음.")
            return 0
        store = Store(MEMBER / "data" / "control.sqlite3")
        store.project(args.project)
        extractor = openai_extractor(load_api_key())
        completed = 0
        for trial in (1, 2, 3):
            for identity in FINAL_IDS:
                verify()
                output = ROOT / "results" / "myeongseok" / f"{identity}_transcript_r{trial}.json"
                if output.exists():
                    print("기존 결과 보존:", output.name)
                    continue
                if completed >= args.limit:
                    return 0
                wrapped = metered(extractor, store, args.project, str(output.relative_to(ROOT)))
                state = build_graph(wrapped, reader=read_final).invoke({"meeting_id": identity, "trial": trial,
                    "output": output, "demo": False, "practice": False,
                    "run_note": "설정 manifest SHA256=" + digest,
                    "errors": [], "started_at": datetime.now(timezone.utc), "clock": perf_counter()}, config={"recursion_limit": 8})
                completed += 1
                print(output.name, "형식 통과=" + str(state["passed"]), "실행 오류=" + str(bool(state["errors"])))
                if state["errors"]:
                    print("실패 결과를 보존하고 중단합니다. 자동 재호출·프롬프트 수정은 하지 않습니다.")
                    return 1
        print("최종 전사본 27회 결과 준비 완료. 내용 정답 여부는 별도 교차 채점이 필요합니다.")
        return 0
    except Exception as exc:
        print("최종 평가 중단:", type(exc).__name__, "API 오류 원문은 출력하지 않습니다.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
