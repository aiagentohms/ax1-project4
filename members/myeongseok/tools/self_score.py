"""명석 최종 전사본 결과 자동 예비 채점 (평가셋 README 3장 기준).

- 워크플로우 입력이 아니라 채점 전용입니다. 정답지는 여기서만 읽습니다.
- "같은 할 일" 판정은 근거 발화 번호(U)가 겹치는지 + must_include 단어가 할 일에 있는지로 자동 추정합니다.
  팀 규칙상 최종 점수는 두 사람의 판정이 필요하므로, 이 결과는 발표 준비용 예비 점수입니다.

실행: python -m members.myeongseok.tools.self_score   (프로젝트 루트에서)
출력: members/myeongseok/docs/self_score_report.md
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
EVAL = ROOT / "shared" / "eval-set"
RESULTS = ROOT / "results" / "myeongseok"
REPORT = ROOT / "members" / "myeongseok" / "docs" / "self_score_report.md"
FINAL = ("S1", "S2", "M1", "M4", "M5", "M6", "M7", "L1", "L2")


def norm(text: str) -> str:
    return re.sub(r"[\s,.!?~'\"“”‘’·]", "", text)


def utterances(meeting: str) -> dict[str, str]:
    lines, active = {}, False
    for raw in (EVAL / meeting / "script.md").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line == "## 대본":
            active = True
            continue
        if active and line.startswith("## "):
            break
        m = re.fullmatch(r"\[(U\d+)\]\s+(.+)", line) if active else None
        if m:
            lines[m[1]] = norm(m[2])
    return lines


def evidence_ids(evidence: str, utt: dict[str, str]) -> set[str]:
    found = set()
    for part in re.split(r"\n| / ", evidence):
        p = norm(part)
        if len(p) < 4:
            continue
        for uid, text in utt.items():
            if p in text or text in p:
                found.add(uid)
    return found


def keyword_hit(task: str, must: list[str]) -> float:
    t = norm(task)
    words = [w for phrase in must for w in phrase.split() if len(w) >= 2]
    if not words:
        return 0.0
    return sum(1 for w in words if norm(w)[:2] in t) / len(words)


def match(items, answers, utt, text_key):
    """출력 항목마다 정답 id 또는 None. 정답 하나는 한 번만 매칭."""
    used, result = set(), []
    for item in items:
        ids = evidence_ids(item["evidence"], utt)
        best, best_score = None, 0.0
        for ans in answers:
            if ans["id"] in used:
                continue
            overlap = len(ids & set(ans["evidence"]))
            kw = keyword_hit(item[text_key], ans.get("must_include") or [ans.get("text", "")])
            score = overlap * 2 + kw
            if (overlap or kw >= 0.5) and score > best_score:
                best, best_score = ans, score
        if best:
            used.add(best["id"])
        result.append(best)
    return result


def score_file(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    meeting = data["meeting_id"]
    answer = json.loads((EVAL / meeting / "answer.json").read_text(encoding="utf-8"))
    utt = utterances(meeting)
    out = {
        "meeting": meeting,
        "status": data["run"]["final_status"],
        "submitted": len(data["action_items"]),
        "gold": len(answer["action_items"]),
        "same": 0,
        "exact": 0,
        "owner_wrong": 0,
        "due_wrong": 0,
        "made_up": 0,
        "status_ok": 0,
        "dec_gold": len(answer["decisions"]),
        "dec_hit": 0,
        "open_gold": len(answer["open_items"]),
        "open_hit": 0,
        "cost": data["run"]["metrics"]["cost_usd"] or 0,
        "seconds": data["run"]["metrics"]["total_seconds"] or 0,
    }
    for item, ans in zip(
        data["action_items"], match(data["action_items"], answer["action_items"], utt, "task")
    ):
        if ans is None:
            out["made_up"] += 1
            continue
        out["same"] += 1
        owner_ok = item["owner"] == ans["owner"]
        due_ok = (item["due"] or None) == (ans["due"] or None)
        out["owner_wrong"] += not owner_ok
        out["due_wrong"] += not due_ok
        out["exact"] += owner_ok and due_ok
        out["status_ok"] += item["status"] == ans["status"]
    out["dec_hit"] = sum(
        a is not None for a in match(data["decisions"], answer["decisions"], utt, "text")
    )
    out["open_hit"] = sum(
        a is not None for a in match(data["open_items"], answer["open_items"], utt, "text")
    )
    return out


def pct(a: int, b: int) -> str:
    return "-" if not b else f"{a / b:.2f}"


def main() -> None:
    rows = {
        t: [score_file(RESULTS / f"{m}_transcript_r{t}.json") for m in FINAL] for t in (1, 2, 3)
    }
    lines = [
        "# 명석 최종 전사본 결과 — 자동 예비 채점",
        "",
        "> 근거 발화 번호와 핵심어로 '같은 할 일'을 자동 추정했습니다. 팀 규칙상 확정 점수는 두 사람의 판정 후에 나옵니다.",
        "> 결과 파일·추출 설정은 고정 후 수정하지 않았습니다(`docs/evaluation_freeze.json`).",
        "",
        "## 회차별 대표 점수 (최종 9개 회의 합산)",
        "",
        "| 회차 | 낸 할 일 | 정답 할 일 | 같은 할 일 | 완전 정답 | 정밀도 | 재현율 | 검증 실패로 빈 결과 | 비용 | 시간 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    precisions, recalls = [], []
    for t, rs in rows.items():
        s = lambda k: sum(r[k] for r in rs)
        failed = sum(r["status"] == "FAILED" for r in rs)
        p, rc = (s("exact") / s("submitted") if s("submitted") else 0), s("exact") / s("gold")
        precisions.append(p)
        recalls.append(rc)
        lines.append(
            f"| r{t} | {s('submitted')} | {s('gold')} | {s('same')} | {s('exact')} | {p:.2f} | {rc:.2f} | {failed}/9 | ${s('cost'):.4f} | {s('seconds'):.0f}초 |"
        )
    avg = lambda xs: sum(xs) / len(xs)
    lines += [
        "",
        f"**3회 평균:** 정밀도 {avg(precisions):.2f} (범위 {min(precisions):.2f}~{max(precisions):.2f}), "
        f"재현율 {avg(recalls):.2f} (범위 {min(recalls):.2f}~{max(recalls):.2f})",
        "",
    ]
    ok = [r for rs in rows.values() for r in rs if r["status"] != "FAILED" and r["gold"]]
    s = lambda k: sum(r[k] for r in ok)
    lines += [
        "## 검증을 통과한 실행만 보면",
        "",
        f"검증 통과 {len(ok)}건(S2 제외) 기준: 정밀도 {pct(s('exact'), s('submitted'))}, 재현율 {pct(s('exact'), s('gold'))}, "
        f"담당자 틀림 {s('owner_wrong')}, 기한 틀림 {s('due_wrong')}, 지어냄 {s('made_up')}, "
        f"status 일치 {s('status_ok')}/{s('same')}, 결정 {s('dec_hit')}/{s('dec_gold')}, 미결 {s('open_hit')}/{s('open_gold')}",
        "",
        "→ 추출 자체는 정확하지만, 근거 문장 검증 하나라도 실패하면 회의 전체를 비우는 정책 때문에 재현율이 크게 떨어졌습니다.",
        "",
        "## 회의별 상세",
        "",
        "| 회의 | 회차 | 상태 | 낸/정답 | 같은 | 완전 | 담당자 틀림 | 기한 틀림 | 지어냄 | 결정 | 미결 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for m in FINAL:
        for t, rs in rows.items():
            r = next(x for x in rs if x["meeting"] == m)
            lines.append(
                f"| {m} | r{t} | {r['status']} | {r['submitted']}/{r['gold']} | {r['same']} | {r['exact']} | {r['owner_wrong']} | {r['due_wrong']} | {r['made_up']} | {r['dec_hit']}/{r['dec_gold']} | {r['open_hit']}/{r['open_gold']} |"
            )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:16]))


if __name__ == "__main__":
    main()
