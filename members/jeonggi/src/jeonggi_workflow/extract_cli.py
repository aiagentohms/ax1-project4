"""전사본으로 선택형 로컬 LLM 추출을 독립 실행한다."""
import argparse
from pathlib import Path
import sqlite3
import sys

from .integrations.llm import create_backend
from .storage.extract_audit import ExtractionAudit
from .workflow.extract import run_extraction
from .workflow.extract_contract import ExtractionError, load_profile
from .workflow.extract_input import load_extraction_input
from .workflow.source_review import run_source_review


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="로컬 추출 모델을 선택해 팀장 검토 전 초안 생성")
    parser.add_argument("--profile-file", type=Path, required=True, help="로컬 모델 프로필 TOML")
    parser.add_argument("--llm", required=True, help="모델 프로필 별칭 (예: local)")
    parser.add_argument("--input", type=Path, required=True, help="회의 input.json")
    parser.add_argument("--transcript", type=Path, required=True, help="script.md 또는 transcript.json")
    parser.add_argument("--trial", type=int, choices=(1, 2, 3), required=True, help="명시적 비교 회차")
    parser.add_argument("--run-id", help="비교 그룹 ID (생략 시 전사 실행 ID 또는 입력 기반 ID)")
    parser.add_argument("--output-dir", type=Path, default=Path("members/jeonggi/.runtime/llm-eval"))
    parser.add_argument("--audit-db", type=Path, default=Path("members/jeonggi/.runtime/state.sqlite3"))
    parser.add_argument("--source-review", action="store_true", help="초안 생성 뒤 원문을 한 번 대조해 수정 제안만 저장")
    args = parser.parse_args(argv)
    try:
        profile = load_profile(args.profile_file, args.llm)
        data = load_extraction_input(args.input, args.transcript)
        backend = create_backend(profile)
        audit = ExtractionAudit(args.audit_db)
        product = run_extraction(data, profile, backend, audit=audit,
                                 output_dir=args.output_dir, trial=args.trial, run_id=args.run_id)
    except ExtractionError as error:
        print(f"추출 실패: {error.code}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("추출 실패: extract_storage_failed", file=sys.stderr)
        return 2
    print(product)
    if args.source_review:
        try:
            run_source_review(data, profile, backend, audit=audit, draft=product)
        except ExtractionError as error:
            print(f"원문 대조 실패 (초안 유지): {error.code}", file=sys.stderr)
            return 2
        except (OSError, sqlite3.Error):
            print("원문 대조 실패 (초안 유지): review_storage_failed", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
