"""원문·키·업무 ID 없이 현재 서비스 상태와 보존된 작업 집계를 확인한다."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from dotenv import dotenv_values

from members.myeongseok.src.workflow import MEMBER
from members.myeongseok.tools.launch_dispatch import ready

TABLES = {
    "접수": "slack_intakes",
    "전사": "audio_jobs",
    "추출": "live_extractions",
    "등록": "registration_batches",
}


def read_statuses(path: Path) -> dict[str, dict[str, int]]:
    # 진단만으로 빈 장부를 만들거나 기존 장부에 쓰지 않는다.
    if not path.exists():
        return {}
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2) as db:
        existing = {
            row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        return {
            label: dict(
                db.execute("SELECT status,count(*) FROM " + table + " GROUP BY status").fetchall()
            )
            for label, table in TABLES.items()
            if table in existing
        }


def main() -> int:
    settings = dotenv_values(MEMBER / ".env", interpolate=False)
    services = ["slack", "tunnel"]
    if (settings.get("STT_ENABLED") or "false").lower() == "true":
        services.insert(1, "speech")
    healthy = True
    for name in services:
        try:
            ok = ready(name)
        except Exception:
            ok = False
        print(name + (": 정상" if ok else ": 연결·설정 확인 필요"))
        healthy = healthy and ok
    try:
        statuses = read_statuses(MEMBER / "data/control.sqlite3")
        print("작업 집계 (완료·과거 실패 포함, 실패 누적 수가 현재 서버 중단을 뜻하지는 않습니다):")
        for label, counts in statuses.items():
            print(
                label
                + ": "
                + ", ".join(state + "=" + str(count) for state, count in counts.items())
            )
        if not statuses:
            print("아직 작업 장부가 없습니다.")
    except (OSError, sqlite3.Error):
        healthy = False
        print("로컬 장부: 읽기 확인 실패. 원본 장부는 변경하지 않았습니다.")
    print("문제가 있으면 Start_Dispatch.cmd 실행 후 다시 확인하세요.")
    print("Notion·Calendar는 이 진단에서 실제 API 인증을 검사하거나 변경하지 않습니다.")
    return 0 if healthy else 1


if __name__ == "__main__":
    raise SystemExit(main())
