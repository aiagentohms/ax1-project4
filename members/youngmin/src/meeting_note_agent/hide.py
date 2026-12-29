"""현황에서 빼기: 밖에서 지운 회의를 현황판 · 홈 탭 · 알림에서 뺀다. 저장소의 기록은 지우지 않고, 밖의 서비스도 부르지 않는다.

사용법 (저장소 루트에서). 바꾼 뒤 봇을 다시 켜야 현황판이 새로 그려진다.
  uv run --project members/youngmin python -m meeting_note_agent.hide                                  (목록 보기)
  uv run --project members/youngmin python -m meeting_note_agent.hide --before "2026-12-29 15:00"      (이 시각 전에 접수한 회의를 모두 빼기)
  uv run --project members/youngmin python -m meeting_note_agent.hide <실행ID> <실행ID>                 (골라서 빼기)
  uv run --project members/youngmin python -m meeting_note_agent.hide --undo <실행ID>                   (되돌리기)
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime

from . import config
from .store import Store

#: 승인을 기다리는 회의는 빼지 않는다. 뺀 뒤에 승인하면 등록은 되는데 어디에도 보이지 않는다. 그런 회의는 Slack 에서 [거절] 로 끝낸다.
_ENDED = ("SUCCEEDED", "MANUAL_REQUIRED")


def _line(run: dict) -> str:
    meeting = json.loads(run["material"])["meeting"]
    return f"{'뺌  ' if run['hidden_at'] else '보임'}  {run['run_id']}  접수 {run['created_at'][:16].replace('T', ' ')}  {meeting['title']} ({meeting['date']})"


def main() -> None:
    parser = argparse.ArgumentParser(description="지운 회의를 현황판 · 홈 탭 · 알림에서 빼기")
    parser.add_argument("run_ids", nargs="*", metavar="실행ID")
    parser.add_argument("--before", type=datetime.fromisoformat, metavar="시각", help='이 시각 전에 접수한 회의를 모두 뺀다. 예: "2026-12-29 15:00"')
    parser.add_argument("--undo", action="store_true", help="뺀 회의를 되돌린다")
    args = parser.parse_args()
    if args.before and (args.run_ids or args.undo):
        parser.error("--before 는 혼자 씁니다.")
    if args.undo and not args.run_ids:
        parser.error("--undo 뒤에 되돌릴 실행 ID 를 적습니다.")
    store, run_ids = Store(config.DB_PATH), args.run_ids
    if args.before:
        #: 시간대를 적지 않은 시각은 이 컴퓨터의 시간대로 읽는다.
        run_ids = [r["run_id"] for r in store.runs_in(*_ENDED) if datetime.fromisoformat(r["created_at"]) < args.before.astimezone()]
    changed = [store.hide(run_id, not args.undo) for run_id in run_ids]
    for run in sorted(store.runs_in(*_ENDED) + store.runs_in(*_ENDED, hidden=True), key=lambda r: r["created_at"]):
        print(_line(run))
    if args.before or args.run_ids:
        print(f"\n{sum(changed)}건을 {'되돌렸습니다' if args.undo else '뺐습니다'}. 봇을 다시 켜면 현황판이 새로 그려집니다.")
    for run_id, ok in zip(run_ids, changed):
        if not ok:
            print(f"그대로 둠: {run_id} (등록이 끝난 회의가 아니거나 이미 그 상태입니다)")


if __name__ == "__main__":
    main()
