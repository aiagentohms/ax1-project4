"""외부 서비스 없이 운영 기반을 확인하는 개발용 명령입니다."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from pydantic import ValidationError

from shared.schemas.result import ResultFile

from .approval import Approvals
from .control import Store
from .workflow import MEMBER, ROOT


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="로컬 프로젝트·예산·승인 대기 관리")
    parser.add_argument("--data-dir", type=Path, default=MEMBER / "data")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ["init", "budget", "limit", "allow", "request", "import-practice"]:
        command = commands.add_parser(name)
        command.add_argument("--project", default="dispatch")
        if name == "init":
            command.add_argument("--admin", required=True)
        if name in {"limit", "allow", "import-practice"}:
            command.add_argument("--actor", required=True)
        if name == "limit":
            command.add_argument("--usd", required=True)
        if name == "allow":
            command.add_argument("--user", required=True)
        if name == "request":
            command.add_argument("--meeting", choices=["P1", "P2"], required=True)
            command.add_argument("--trial", choices=[1, 2, 3], type=int, default=1)
            command.add_argument("--approver", required=True)
    for name in ["status", "decide", "reassign"]:
        command = commands.add_parser(name)
        command.add_argument("approval")
        if name in {"decide", "reassign"}:
            command.add_argument("--actor", required=True)
        if name == "decide":
            command.add_argument("--version", type=int, required=True)
            command.add_argument("--decision", choices=["approve", "reject"], required=True)
        if name == "reassign":
            command.add_argument("--approver", required=True)
    args = parser.parse_args()
    store = Store(args.data_dir / "control.sqlite3")
    approvals = Approvals(store, args.data_dir / "checkpoints.sqlite3")
    try:
        if args.command == "init":
            store.create_project(args.project, args.admin)
            print("프로젝트 등록 완료. 기본 하루 LLM 상한 $1 (한국 날짜 기준).")
        elif args.command == "budget":
            print(json.dumps(store.budget(args.project), ensure_ascii=False, indent=2))
        elif args.command == "limit":
            store.set_limit(args.project, args.actor, args.usd)
            print("비용 상한 변경 완료.")
        elif args.command == "allow":
            store.allow_approver(args.project, args.actor, args.user)
            print("승인 가능자 등록 완료.")
        elif args.command == "import-practice":
            count = 0
            for path in sorted(
                (ROOT / "results" / "myeongseok" / "practice").glob("*_transcript_r*.json")
            ):
                result = ResultFile.model_validate_json(path.read_text(encoding="utf-8"))
                if not any(model.provider == "openai" for model in result.run.models):
                    continue
                if result.run.metrics.cost_usd is None:
                    raise ValueError("미확정 비용 기록이 있어 자동 이관을 중단했습니다.")
                store.import_charge(
                    args.project,
                    args.actor,
                    str(path.relative_to(ROOT)),
                    result.run.metrics.cost_usd,
                    result.run.started_at,
                )
                count += 1
            print(f"기존 연습 실행 {count}개 비용 이관 확인 완료. 중복 실행은 합산하지 않습니다.")
        elif args.command == "request":
            path = (
                ROOT
                / "results"
                / "myeongseok"
                / "practice"
                / f"{args.meeting}_transcript_r{args.trial}.json"
            )
            result = ResultFile.model_validate_json(path.read_text(encoding="utf-8"))
            if result.run.errors or result.run.final_status != "PLANNED":
                raise ValueError("오류 없는 PLANNED 결과만 승인 검토할 수 있습니다.")
            payload = result.model_dump(mode="json", exclude={"run"})
            approval_id = store.create_approval(args.project, args.approver, payload)
            state = approvals.start(approval_id)
            print(f"승인 요청 ID: {approval_id}")
            print(f"상태: {state['status']}; 요청 버전: 1")
            print(
                "프로그램 종료 후에도 대기 상태를 보존합니다. 아직 외부 서비스에는 등록하지 않았습니다."
            )
        elif args.command == "status":
            print(json.dumps(store.approval(args.approval), ensure_ascii=False, indent=2))
        elif args.command == "reassign":
            store.reassign(args.approval, args.actor, args.approver)
            print("승인자 변경 완료. 이전 예약 알림은 취소됐습니다.")
        else:
            state = approvals.resume(args.approval, args.actor, args.version, args.decision)
            print(f"상태: {state['status']}. 외부 등록은 아직 연결하지 않았습니다.")
        return 0
    except ValidationError:
        print("실행 중단: 결과 파일의 스키마가 맞지 않습니다.", file=sys.stderr)
    except sqlite3.IntegrityError:
        print("실행 중단: 이미 등록된 식별자입니다.", file=sys.stderr)
    except (OSError, ValueError, PermissionError) as exc:
        print(f"실행 중단: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
