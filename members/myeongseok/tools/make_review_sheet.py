"""사람 두 명의 교차 채점용 빈 판정 칸을 만듭니다. 정답 파일은 읽지 않습니다."""

import csv
import json
import sys

from members.myeongseok.src.final_eval import FINAL_IDS
from members.myeongseok.src.workflow import MEMBER, ROOT


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    rows = []
    for identity in FINAL_IDS:
        for trial in (1, 2, 3):
            path = ROOT / "results" / "myeongseok" / f"{identity}_transcript_r{trial}.json"
            result = json.loads(path.read_text(encoding="utf-8"))
            for item in result["action_items"] or [{}]:
                rows.append(
                    {
                        "meeting_id": identity,
                        "trial": trial,
                        "run_status": result["run"]["final_status"],
                        "predicted_task": item.get("task", "(출력 없음)"),
                        "predicted_owner": item.get("owner"),
                        "predicted_due": item.get("due"),
                        "evidence": item.get("evidence"),
                    }
                )
    fields = [
        "meeting_id",
        "trial",
        "run_status",
        "predicted_task",
        "predicted_owner",
        "predicted_due",
        "evidence",
        "judge_1_answer_id",
        "judge_1_complete",
        "judge_2_answer_id",
        "judge_2_complete",
        "consensus",
        "notes",
    ]

    def safe(value: object) -> object:
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    output = MEMBER / "docs" / "cross_review.csv"
    with output.open("x", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: safe(value) for key, value in row.items()})
    print("교차 판정용 빈 양식 작성 완료:", len(rows), "행. 사람 판정 칸은 비워 두었습니다.")


if __name__ == "__main__":
    main()
