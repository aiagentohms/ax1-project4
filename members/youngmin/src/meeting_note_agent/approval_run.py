"""승인 실행기: 터미널에서 승인까지 멈췄다 이어 가 본다. 등록은 가짜라 밖에 아무것도 쓰지 않는다.

사용법 (저장소 루트에서)
  uv run --project members/youngmin python -m meeting_note_agent.approval_run start P2 --by 영민      (실제 LLM 호출)
  uv run --project members/youngmin python -m meeting_note_agent.approval_run approve <실행ID> <판> --by 영민
  uv run --project members/youngmin python -m meeting_note_agent.approval_run reject  <실행ID> <판> --by 영민 --reason "사유"
  uv run --project members/youngmin python -m meeting_note_agent.approval_run show    <실행ID>
  uv run --project members/youngmin python -m meeting_note_agent.approval_run recover
"""
#: ──────────────────────────────────────────────────────────────────────
#: 2단계 읽는 순서 4/4 — approval_run.py
#: Slack 문(3단계)이 생기기 전에 승인 흐름을 손으로 돌려 보는 문이다.
#: start 가 끝나면 프로세스가 완전히 끝난다. 그 뒤 approve 를 따로 실행해도 이어지는 것이 체크포인터가 하는 일이다.
#: <판> 을 직접 적게 한 이유: Slack 버튼에는 그 버튼을 만들 때의 판이 실린다. 여기서는 사람이 그 역할을 한다.
#: ──────────────────────────────────────────────────────────────────────
from __future__ import annotations

import argparse
import json
import os

from . import config
from .approval import ApprovalService
from .store import AlreadyRunning
from .transcript import load_eval_meeting
from .usage import require_price

_MESSAGE = {
    "applied": "반영했습니다.",
    "denied": "이 회의의 승인자가 아닙니다. 바뀐 것은 없습니다.",
    "already": "이미 처리된 요청입니다. 바뀐 것은 없습니다.",
    "stale": "초안이 바뀌었습니다. show 로 지금 판을 확인해 주세요.",
}


def fake_register(draft: dict) -> list[dict]:
    """가짜 등록: 화면에 찍기만 한다. 4단계에서 진짜 도구로 바뀐다."""
    for item in draft["action_items"]:
        print(f"  [가짜 등록] {item['owner'] or '담당자 없음'} · {item['due'] or '기한 없음'} · {item['task']}")
    return [{"tool": "other", "action": "create", "external_id": f"fake-{n}", "status": "ok"} for n, _ in enumerate(draft["action_items"], 1)]


def _show(service: ApprovalService, run_id: str) -> None:
    run = service.store.get_run(run_id)
    if run is None:
        raise SystemExit(f"없는 실행입니다: {run_id}")
    print(f"{run_id} · {run['meeting_key']} · {run['status']} · 승인자 {run['approver']} · 판 {run['draft_version']}")
    if run["reason"]:
        print(f"사유: {run['reason']}")
    if run["draft_version"]:
        print(json.dumps(service.store.get_draft(run_id, run["draft_version"]), ensure_ascii=False, indent=2))
    for p in service.store.presses(run_id):
        print(f"누름 {p['pressed_at']} · {p['user']} · {p['action']} · {p['result']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="승인에서 멈췄다 이어 가는 실행 (등록은 가짜)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("start", help="회의를 넣고 승인 대기까지 (실제 LLM 호출)")
    p.add_argument("meeting_id", help="연습용 회의: P1, P2")
    p.add_argument("--by", required=True, help="승인자 이름")
    for name in ("approve", "reject"):
        p = sub.add_parser(name)
        p.add_argument("run_id")
        p.add_argument("version", help="보고 있는 초안의 판")
        p.add_argument("--by", required=True, help="누르는 사람")
        p.add_argument("--reason", help="거절 사유")
    sub.add_parser("show").add_argument("run_id")
    sub.add_parser("recover", help="꺼져서 멈춘 실행 잇기 (다른 실행이 돌고 있지 않을 때만)")
    args = parser.parse_args()

    if args.command == "start":
        require_price(config.OPENAI_MODEL)
        if not os.getenv("OPENAI_API_KEY"):
            raise SystemExit("OPENAI_API_KEY 가 없습니다. members/youngmin/.env.example 을 .env 로 복사해 키를 넣으세요.")

    service = ApprovalService(register=fake_register)
    if args.command == "start":
        meeting, utterances = load_eval_meeting(args.meeting_id)
        try:
            run = service.start(meeting, utterances, approver=args.by)
        except AlreadyRunning:
            raise SystemExit(f"{args.meeting_id}: 진행 중이거나 등록이 끝난 실행이 이미 있습니다. 처음부터 다시 보려면 {config.DB_PATH.parent} 를 지우세요.")
        _show(service, run["run_id"])
        if run["status"] == "WAITING_APPROVAL":
            print(f"\n승인을 기다립니다. 이 프로세스는 끝납니다. 이어 가려면:\n  … approval_run approve {run['run_id']} {run['draft_version']} --by {args.by}")
    elif args.command == "show":
        _show(service, args.run_id)
    elif args.command == "recover":
        print("이은 실행:", service.recover() or "없음")
    else:
        try:
            result = service.decide(args.run_id, args.by, args.command, args.version, args.reason)
        except KeyError:
            raise SystemExit(f"없는 실행입니다: {args.run_id}")
        print(_MESSAGE[result])
        print("상태:", service.store.get_run(args.run_id)["status"])


if __name__ == "__main__":
    main()
