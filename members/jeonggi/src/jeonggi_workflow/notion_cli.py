"""지정한 테스트 DB의 읽기 점검과 로컬 운영자의 명시적 게시 승인."""
import argparse
import os
from pathlib import Path
import sqlite3
import sys

from dotenv import dotenv_values

from .integrations.notion import NotionClient, NotionError
from .storage.notion_publish import NotionPublishStore, PublishError, PublishOutcome
from .workflow.notion_publish import NotionPublisher

_HELP = {
    "notion_config_missing": "Notion 전용 로컬 .env가 아직 없습니다. README의 권한과 저장 위치를 확인하세요.",
    "notion_config_location": "--env에는 저장소 밖 .env 파일의 절대 경로를 넣으세요.",
    "notion_config_invalid": "Notion 전용 .env를 UTF-8로 저장하고 변수 이름을 확인하세요.",
    "notion_token_invalid": "Notion 전용 .env의 NOTION_API_TOKEN을 확인하세요.",
    "notion_invalid_id": "DB 링크가 아닌 원본 테스트 DB의 데이터 소스 ID를 지정하세요.",
    "notion_http_401": "내부 연결 토큰이 유효한지 확인하세요.",
    "notion_http_403": "테스트 DB에 부여한 접근 권한과 연결의 읽기·추가·수정 권한을 확인하세요.",
    "notion_http_404": "원본 테스트 DB가 연결에 공유되었는지와 데이터 소스 ID를 확인하세요.",
    "notion_http_429": "Notion 호출 한도에 걸렸습니다. 반영 상태를 먼저 확인하세요.",
    "notion_schema_required": "테스트 DB에 제목 속성과 텍스트 유형 Automation Key 속성이 필요합니다.",
    "publish_runtime_missing": "--runtime-dir에 초안과 state.sqlite3가 있는 기존 로컬 폴더를 지정하세요.",
    "publish_draft_not_ready": "날짜·화자 확인 뒤 검증이 끝난 초안만 게시 검토를 열 수 있습니다.",
    "publish_draft_unverified": "초안·근거 파일과 성공한 추출 기록이 일치하지 않아 게시하지 않았습니다.",
    "publish_stale": "초안이나 승인 화면이 바뀌었습니다. 최신 초안을 다시 검토하세요.",
    "publish_approver_mismatch": "현재 OS 계정과 .env에 지정한 NOTION_APPROVER_LOGIN이 일치해야 합니다.",
    "publish_tty_required": "게시 결정은 로그인한 사용자의 대화형 로컬 터미널에서만 받습니다.",
    "publish_item_not_eligible": "확정된 담당자가 있는 업무 번호만 선택할 수 있습니다.",
    "publish_duplicate_tasks": "같은 업무·담당자·기한의 중복이 있습니다. --items로 한 항목만 선택하세요.",
    "publish_text_not_supported": "게시할 일부 내용이 너무 길거나 표시할 수 없는 문자를 포함합니다.",
    "publish_plan_too_large": "이 테스트 단계의 상한은 업무 20개와 회의록 본문 80개입니다.",
}


def _settings(path: Path) -> tuple[NotionClient, str]:
    if not path.is_absolute() or path.name != ".env":
        raise PublishError("notion_config_location")
    path = path.resolve()
    if path.name != ".env" or any((parent / ".git").exists() for parent in path.parents):
        raise PublishError("notion_config_location")
    if not path.is_file():
        raise PublishError("notion_config_missing")
    try:
        if path.stat().st_size > 16_384:
            raise PublishError("notion_config_invalid")
        values = dotenv_values(path, interpolate=False, encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise PublishError("notion_config_invalid") from None
    approver = values.get("NOTION_APPROVER_LOGIN") or ""
    return (NotionClient(values.get("NOTION_API_TOKEN") or "", values.get("NOTION_TEST_DATA_SOURCE_ID") or ""),
            approver.casefold() if os.name == "nt" else approver)


def _actor() -> str:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise PublishError("publish_tty_required")
    try:
        actor = os.getlogin()
    except OSError:
        raise PublishError("publish_approver_mismatch") from None
    return actor.casefold() if os.name == "nt" else actor


def _show(outcome: PublishOutcome | None) -> int:
    if outcome is None:
        print("Notion 게시 요청 없음")
        return 0
    print(f"Notion 게시 상태: {outcome.state}")
    if outcome.meeting_page_id and outcome.state == "SUCCEEDED":
        print(f"재조회한 회의록: {outcome.meeting_url or outcome.meeting_page_id}")
    if outcome.error_code:
        print(f"원인: {outcome.error_code}")
    if outcome.state in {"MANUAL_REQUIRED", "EXECUTING"}:
        print("다시 등록하지 말고 해당 실행의 SQLite 이벤트와 테스트 DB의 Automation Key를 먼저 대조하세요.")
    return 0 if outcome.state in {"SUCCEEDED", "REJECTED", "WAITING_APPROVAL"} else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    default = Path(os.environ["LOCALAPPDATA"]) / "JeonggiNotionTest" / ".env" if os.environ.get("LOCALAPPDATA") else None
    parser.add_argument("--env", type=Path, default=default, help="저장소 밖의 Notion 전용 .env")
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("check", help="지정한 테스트 데이터 소스와 속성 읽기 점검. 쓰기 없음")
    publish = modes.add_parser("publish", help="출력을 미리 보고 승인한 초안만 게시")
    status = modes.add_parser("status", help="동일 실행의 로컬 게시 상태 조회. Notion 호출 없음")
    for command in (publish, status):
        command.add_argument("--runtime-dir", type=Path, required=True)
        command.add_argument("--run-id", required=True)
    publish.add_argument("--items", type=int, nargs="*", help="게시할 할 일 번호를 선택. 생략하면 확정 항목 전체")
    args = parser.parse_args(argv)
    try:
        if args.mode == "status":
            return _show(NotionPublishStore(args.runtime_dir).status(args.run_id))
        actor = _actor() if args.mode == "publish" else None
        if args.env is None:
            raise PublishError("notion_config_missing")
        client, approver = _settings(args.env)
        if args.mode == "check":
            client.check()
            print("Notion 테스트 DB 접근 및 스키마 읽기 확인. 페이지 변경 없음.")
            return 0
        assert actor is not None
        if not actor or actor != approver:
            raise PublishError("publish_approver_mismatch")
        publisher = NotionPublisher(args.runtime_dir, client, approver)
        current = publisher.status(args.run_id)
        if current and current.state != "WAITING_APPROVAL":
            return _show(current)
        plan = publisher.prepare(args.run_id, actor, items=tuple(args.items) if args.items is not None else None)
        print(f"대상: Notion 전용 테스트 데이터 소스 {plan.data_source_id}")
        print(f"실행: {plan.run_id} / {plan.stamp.draft}")
        for record in plan.records:
            print(f"\n{record.title} (항목 {record.key.rpartition(':')[2]})")
            for paragraph in record.paragraphs:
                print(f"  {paragraph}")
        print(f"로컬에만 남는 할 일: {plan.held}개. 후속 실패 시 이 실행에서 생성·검증한 미변경 페이지는 휴지통으로 이동합니다.")
        word = f"PUBLISH {plan.revision[:12]}"
        answer = input(f"게시 승인: {word} / 거절: REJECT / 그 외: 승인 대기 유지\n> ")
        if answer == word or answer == "REJECT":
            return _show(publisher.decide(plan, actor, "approve" if answer == word else "reject"))
        print("게시하지 않았습니다. 승인 대기 상태를 유지합니다.")
        return 0
    except (EOFError, KeyboardInterrupt):
        print("중단했습니다. 승인 이후 중단했다면 status로 실행 상태를 먼저 확인하세요.", file=sys.stderr)
        return 1
    except (PublishError, NotionError) as error:
        print(f"{error}: {_HELP.get(str(error), '실행 상태와 대상 설정을 확인하세요.')}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error):
        print("로컬 상태를 읽거나 저장하지 못했습니다. 반영 여부를 확인하기 전에는 다시 게시하지 마세요.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
