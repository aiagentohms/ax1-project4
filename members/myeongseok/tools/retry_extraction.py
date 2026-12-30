"""실패한 운영 추출 1건을 고정해 준비하고, 사람 승인 뒤에만 새 추출을 예약한다."""

from __future__ import annotations

import argparse
import hashlib
import json
import time

from members.myeongseok.src.archive_store import ArchiveStore
from members.myeongseok.src.control import Store
from members.myeongseok.src.extraction_store import ExtractionStore
from members.myeongseok.src.slack_config import SlackSettings
from members.myeongseok.src.slack_intake import IntakeStore
from members.myeongseok.src.workflow import MEMBER


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["prepare", "execute"])
    parser.add_argument("--approve-one-call", action="store_true")
    args = parser.parse_args()
    settings = SlackSettings.load()
    store = Store(MEMBER / "data/control.sqlite3")
    jobs = ExtractionStore(ArchiveStore(IntakeStore(store, settings)))
    path = MEMBER / "data/evidence_retry_request.json"
    if args.mode == "prepare":
        with store.connect() as db:
            row = db.execute("""SELECT intake,reply FROM live_extractions
                WHERE status='FAILED' AND reply IS NOT NULL ORDER BY rowid DESC LIMIT 1""").fetchone()
        if row is None:
            raise SystemExit("저장 응답이 있는 실패 건이 없습니다.")
        path.write_text(
            json.dumps(
                {
                    "intake": row["intake"],
                    "prepared": time.time(),
                    "reply_digest": hashlib.sha256(row["reply"].encode()).hexdigest(),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        print("최신 실패 1건을 고정했습니다. 사람 승인 전에는 재추출하지 않습니다.")
        return
    if not args.approve_one_call:
        raise SystemExit("사람의 추가 추출 1회 승인이 필요합니다. 승인 전에는 실행하지 마세요.")
    request = json.loads(path.read_text(encoding="utf-8"))
    if time.time() - request["prepared"] > 3600:
        raise SystemExit("준비한 요청이 만료됐습니다. 대상을 다시 확인하세요.")
    jobs.request_retry(request["intake"], settings.admin, request["reply_digest"])
    print("승인한 1건을 새 예산·체크포인트로 예약했습니다. 기존 응답은 보존했습니다.")


if __name__ == "__main__":
    main()
