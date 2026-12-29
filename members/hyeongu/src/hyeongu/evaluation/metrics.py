"""Slack에서 올려 승인한 실행으로 기능 성공률과 처리 시간을 낸다. DB는 읽기만 한다.

    python -m hyeongu.evaluation.metrics
    python -m hyeongu.evaluation.metrics --since 2026-12-23T14:39+09:00

회의 제목과 대본은 읽지 않는다.
"""

import argparse
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median
from typing import LiteralString

import psycopg
from psycopg.rows import class_row

from hyeongu.core.config import settings

# 업무 알림까지 들어간 버전을 쓰기 시작한 때. 그 전 실행은 단계가 덜 만들어져 섞지 않는다
SINCE = datetime.fromisoformat("2026-12-23T14:39+09:00")
KINDS = ("대본", "녹음, 바로 승인", "녹음, 이름을 고친 뒤 승인")

# 평가셋 회의와 명령으로 시작한 실행은 meetings에 없어 빠진다.
# 화자를 나누기 전에 실패한 녹음은 speakers가 비어 있어, 전사 서버를 불렀는지도 본다
QUERY: LiteralString = """
SELECT
    r.status,
    r.event_id LIKE 'rename-%%' AS renamed,
    jsonb_array_length(m.speakers) > 0
        OR coalesce(bool_or(a.detail->>'request' LIKE '%%/jobs/%%'), false) AS audio,
    coalesce(bool_or(a.action = 'approval' AND a.to_status = 'EXECUTING'), false) AS approved,
    min(a.created_at) FILTER (WHERE a.action = 'received') AS received_at,
    min(a.created_at) FILTER (WHERE a.action = 'wait_approval') AS waiting_at,
    min(a.created_at) FILTER (WHERE a.action = 'approval') AS answered_at,
    max(a.created_at) FILTER (
        WHERE a.to_status = r.status AND a.action NOT LIKE '%%_refused'
    ) AS ended_at,
    (array_agg(a.error ORDER BY a.id DESC) FILTER (WHERE a.error IS NOT NULL))[1] AS error
FROM runs r
JOIN meetings m USING (meeting_id)
JOIN audit_logs a USING (run_id)
WHERE r.created_at >= %s
GROUP BY r.run_id, m.meeting_id
ORDER BY r.created_at
"""


@dataclass
class Run:
    status: str
    renamed: bool  # 화자 이름을 고쳐 다시 분석한 실행. 전사는 앞 실행에서 했다
    audio: bool
    approved: bool
    received_at: datetime
    waiting_at: datetime | None
    answered_at: datetime | None
    ended_at: datetime
    error: str | None

    @property
    def kind(self) -> str:
        if not self.audio:
            return KINDS[0]

        return KINDS[2] if self.renamed else KINDS[1]

    @property
    def total(self) -> timedelta:
        return self.ended_at - self.received_at

    @property
    def automatic(self) -> timedelta:
        """총 경과시간에서 승인을 기다린 시간을 뺀 것."""
        assert self.waiting_at is not None and self.answered_at is not None

        return self.total - (self.answered_at - self.waiting_at)


def read_runs(since: datetime) -> list[Run]:
    """open_pool은 테이블을 고치는 SQL을 실행하므로 쓰지 않고, 읽기 전용으로 연결한다."""
    if settings.database_url is None:
        raise SystemExit("DATABASE_URL이 없습니다. .env를 확인하세요.")

    with psycopg.connect(
        settings.database_url.get_secret_value(),
        connect_timeout=5,
        options="-c default_transaction_read_only=on",
    ) as conn:
        return conn.cursor(row_factory=class_row(Run)).execute(QUERY, (since,)).fetchall()


def seconds(times: Iterable[timedelta]) -> str:
    values = [time.total_seconds() for time in times]

    return f"중앙값 {median(values):.1f}초 ({min(values):.1f}~{max(values):.1f}초)"


def reason(error: str | None) -> str:
    """오류의 종류. 검증 오류에는 대본이, 형식 오류에는 이름이 들어 있어 뺀다."""
    return re.sub(r"'.*'", "'…'", (error or "이유 없음").splitlines()[0].split(":")[0])


def main() -> None:
    parser = argparse.ArgumentParser(prog="hyeongu.evaluation.metrics")
    parser.add_argument("--since", type=datetime.fromisoformat, default=SINCE, help="집계 시작 시각")
    since = parser.parse_args().since.astimezone()
    runs = read_runs(since)
    print(f"{since:%Y-%m-%d %H:%M} 뒤에 Slack에서 올린 실행 {len(runs)}개")

    for kind in KINDS:
        group = [run for run in runs if run.kind == kind and run.approved]
        print(f"\n[{kind}] 승인 {len(group)}건")

        if group:
            print(f"  기능 성공률: {sum(run.status == 'SUCCEEDED' for run in group)}/{len(group)}")
            # 아직 쓰는 중이면 걸린 시간을 알 수 없다
            done = [run for run in group if run.status not in ("EXECUTING", "COMPENSATING")]
            if done:
                print(f"  자동 처리 시간: {seconds(run.automatic for run in done)}, n={len(done)}")
                print(f"  총 경과시간: {seconds(run.total for run in done)}, n={len(done)}")

    failed = [run for run in runs if run.status == "FAILED" and not run.approved]
    print(f"\n승인 전에 실패: {len(failed)}건")
    for run in failed:
        print(f"  {'녹음' if run.audio else '대본'}: {reason(run.error)}")

    print(f"거절: {sum(run.status == 'REJECTED' for run in runs)}건 (이름을 고치려고 끝낸 것 포함)")


if __name__ == "__main__":
    main()
