"""감사 기록: 실행마다 무슨 일이 있었는지 파일에 한 줄씩 덧붙인다. 글과 비밀 값은 적지 않는다.

사용법 (저장소 루트에서. 읽기만 한다)
  uv run --project members/youngmin python -m meeting_note_agent.audit            (마지막 실행)
  uv run --project members/youngmin python -m meeting_note_agent.audit <실행ID>
  연습(slack_door --dry, approval_run)의 기록은 끝에 --dry 를 붙인다
"""
from __future__ import annotations

import argparse
import json
import logging
import threading
from datetime import datetime
from pathlib import Path

from . import config

_SHORTENED = ("actor", "external_id")

_WORKING = ("VALIDATED", "EXECUTING", "COMPENSATING")


def path_for(db_path: Path) -> Path:
    """저장소 옆의 기록 파일. runs.db → runs.audit.jsonl"""
    return db_path.with_suffix(".audit.jsonl")


def read(path: Path) -> list[dict]:
    """기록을 처음부터 끝까지 읽는다."""
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else []:
        try:
            rows.append(json.loads(line))
        except ValueError:
            logging.warning("읽을 수 없는 감사 기록 한 줄을 건너뜀: %s", path)
    return rows


class Audit:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._last = {r["run_id"]: r["seq"] for r in read(path)}

    def add(self, run_id: str, event: str, **facts) -> None:
        """한 줄을 덧붙인다. 값이 None 인 칸은 적지 않는다."""
        with self._lock:
            self._last[run_id] = seq = self._last.get(run_id, 0) + 1
            row = {"ts": datetime.now().astimezone().isoformat(timespec="milliseconds"), "run_id": run_id, "seq": seq, "event": event}
            try:
                row |= {k: _tail(v) if k in _SHORTENED else v for k, v in facts.items() if v is not None}
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
            except Exception:
                logging.exception("감사 기록을 남기지 못함 %s", run_id)


def _tail(value: str) -> str:
    return "…" + value[-4:]


def working_seconds(rows: list[dict]) -> float:
    """실행 하나의 기록에서 기계가 일한 시간(초). 접수와 승인을 기다린 시간은 뺀다."""
    changes = [(datetime.fromisoformat(r["ts"]), r["status_to"]) for r in rows if r["event"] == "status"]
    return sum((after - since).total_seconds() for (since, status), (after, _) in zip(changes, changes[1:]) if status in _WORKING)


def main() -> None:
    parser = argparse.ArgumentParser(description="실행 하나의 감사 기록 보기")
    parser.add_argument("run_id", nargs="?", help="비우면 마지막 실행")
    parser.add_argument("--dry", action="store_true", help="연습의 기록")
    args = parser.parse_args()
    path = path_for(config.DRY_DB_PATH if args.dry else config.DB_PATH)
    everything = read(path)
    run_id = args.run_id or (everything[-1]["run_id"] if everything else None)
    rows = [r for r in everything if r["run_id"] == run_id]
    if not rows:
        raise SystemExit(f"기록이 없습니다: {run_id or path}")
    print(run_id)
    for r in rows:
        print(f"{r['seq']:>4}  {r['ts'][:23]}  {r['event']:<6}", "  ".join(f"{k}={v}" for k, v in list(r.items())[4:]))
    print(f"기계가 일한 시간 {working_seconds(rows):.1f}초 (접수와 승인을 기다린 시간은 뺌)")


if __name__ == "__main__":
    main()
