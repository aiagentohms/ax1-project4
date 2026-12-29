"""최종용 27회의 채점. 기준의 주인은 평가셋 README 3장이다. 정답 파일은 채점할 때만, 이 폴더에서만 연다.

사람(또는 AI 판정자)은 "낸 것이 정답의 무엇과 같은가" 만 정하고, 담당자 · 기한 대조와 점수는 이 파일이 셈한다.

사용법 (저장소 루트에서. 네트워크와 LLM 을 쓰지 않는다)
  python3 members/youngmin/scoring/score.py sheet <판정자>    빈 판정표 judge_<판정자>.csv 와, 정답 옆에 낸 것을 놓은 packet.md 를 만든다
  python3 members/youngmin/scoring/score.py <판정자> …        점수. 판정자가 둘이면 갈린 것도 보인다

판정 칸에 적는 것: 같은 정답의 ID (`A1`). 결정과 미결은 한 줄에 정답 둘을 합쳤으면 `D1 D2`. 같은 정답이 없으면 `없음`.
"""
from __future__ import annotations

import csv
import json
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
MEETINGS = ("S1", "S2", "M1", "M4", "M5", "M6", "M7", "L1", "L2")
TRIALS = (1, 2, 3)
KINDS = {"할 일": ("action_items", "task"), "결정": ("decisions", "text"), "미결": ("open_items", "text")}
NONE = "없음"


def load(meeting: str, trial: int | None = None) -> dict:
    path = f"shared/eval-set/{meeting}/answer.json" if trial is None else f"results/youngmin/{meeting}_transcript_r{trial}.json"
    return json.loads((ROOT / path).read_text(encoding="utf-8"))


def outputs():
    """낸 것 하나마다 (열쇠, 회의, 회차, 종류, 낸 것)."""
    for m in MEETINGS:
        for t in TRIALS:
            result = load(m, t)
            for kind, (name, _) in KINDS.items():
                for n, item in enumerate(result[name], 1):
                    yield f"{m}-r{t}-{kind}-{n}", m, t, kind, item


def sheet(judge: str) -> None:
    path = HERE / f"judge_{judge}.csv"
    if path.exists():
        raise SystemExit(f"이미 있습니다. 덮어쓰지 않습니다: {path.name}")
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["열쇠", "낸 것", "판정", "메모"])
        w.writerows([key, item[KINDS[kind][1]], "", ""] for key, _, _, kind, item in outputs())
    lines, seen = ["# 채점 자료", "", "정답이 들어 있다. 프롬프트나 코드를 고치는 사람과 AI 에게 보이지 않는다."], None
    for key, m, _, kind, item in outputs():
        if m != seen:
            lines += ["", f"## {m} 정답", "", "```json", json.dumps(load(m), ensure_ascii=False, indent=1), "```", "", f"## {m} 에서 낸 것", ""]
            seen = m
        lines.append(f"- `{key}` {json.dumps(item, ensure_ascii=False)}")
    (HERE.parent / "data" / "packet.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{path.relative_to(ROOT)} 와 members/youngmin/data/packet.md (커밋되지 않는다) 를 만들었습니다")


def read(judge: str) -> dict[str, list[str]]:
    """판정표를 읽는다. 빈칸이나 없는 ID 가 있으면 멈춘다."""
    with (HERE / f"judge_{judge}.csv").open(encoding="utf-8-sig", newline="") as f:
        rows = {r["열쇠"]: r["판정"].replace(",", " ").split() for r in csv.DictReader(f)}
    wrong = []
    for key, m, _, kind, _ in outputs():
        ids = {a["id"] for a in load(m)[KINDS[kind][0]]}
        got = rows.get(key) or []
        if not got or (got != [NONE] and (not set(got) <= ids or (kind == "할 일" and len(got) > 1))):
            wrong.append(key)
    if wrong:
        raise SystemExit(f"{judge}: 판정이 비었거나 없는 ID 입니다: {', '.join(wrong)}")
    return {k: [] if v == [NONE] else v for k, v in rows.items()}


def grade(items: list[dict], answers: list[dict], picks: list[list[str]]) -> dict:
    """회의 하나의 할 일. 정답 하나는 한 번만 센다. 둘로 쪼갰으면 완전 정답인 쪽을 남기고 나머지는 지어낸 것이다."""
    gold = {a["id"]: a for a in answers}
    best: dict[str, tuple] = {}
    for item, pick in zip(items, picks, strict=True):
        if pick:
            a = gold[pick[0]]
            owner, due = item["owner"] == a["owner"], item["due"] == a["due"]
            best[a["id"]] = max(best.get(a["id"], (False,) * 4), (owner and due, owner, due, item["status"] == a["status"]))
    found = list(best.values())
    return {
        "낸 것": len(items), "정답": len(gold), "같은 할 일": len(found), "완전 정답": sum(b[0] for b in found),
        "담당자 틀림": sum(not b[1] for b in found), "기한 틀림": sum(not b[2] for b in found), "상태 맞음": sum(b[3] for b in found),
        "지어냄": len(items) - len(found), "빠뜨림": len(gold) - len(found),
    }


def tally(rows: list[dict]) -> dict:
    return {k: sum(r[k] for r in rows) for k in rows[0]}


def ratio(a: int, b: int) -> str:
    return f"{a / b:.3f} ({a}/{b})" if b else "—"


def score(judge: str) -> dict[str, list[str]]:
    picks = read(judge)
    table = {}
    for m in MEETINGS:
        answer = load(m)
        for t in TRIALS:
            result = load(m, t)
            of = lambda kind: [picks[f"{m}-r{t}-{kind}-{n}"] for n in range(1, len(result[KINDS[kind][0]]) + 1)]
            row = grade(result["action_items"], answer["action_items"], of("할 일"))
            for kind in ("결정", "미결"):
                row |= {f"{kind} 정답": len(answer[KINDS[kind][0]]), f"{kind} 맞음": len({i for p in of(kind) for i in p}), f"{kind} 지어냄": sum(not p for p in of(kind))}
            table[m, t] = row
    print(f"\n# 판정자 {judge}\n\n| 회차 | 정밀도 | 재현율 |\n|---|---|---|")
    runs = [tally([table[m, t] for m in MEETINGS]) for t in TRIALS]
    for t, r in zip(TRIALS, runs):
        print(f"| r{t} | {ratio(r['완전 정답'], r['낸 것'])} | {ratio(r['완전 정답'], r['정답'])} |")
    for name, base in (("정밀도", "낸 것"), ("재현율", "정답")):
        print(f"{name} 평균 {statistics.mean(r['완전 정답'] / r[base] for r in runs):.3f}")
    whole = tally(list(table.values()))
    print(f"3회 합계 {whole}\n\n| 회의 | " + " | ".join(whole) + " |\n|" + "---|" * (len(whole) + 1))
    for m in MEETINGS:
        print(f"| {m} | " + " | ".join(str(v) for v in tally([table[m, t] for t in TRIALS]).values()) + " |")
    return picks


def main(args: list[str]) -> None:
    if not args or args[0].startswith("-"):
        raise SystemExit(__doc__)
    if args[0] == "sheet":
        return sheet(args[1])
    judged = {judge: score(judge) for judge in args}
    if len(judged) == 2:
        (_, a), (_, b) = judged.items()
        split = [k for k, *_ in outputs() if set(a[k]) != set(b[k])]
        print(f"\n두 판정이 같은 것 {len(a) - len(split)}/{len(a)}. 갈린 것:")
        for k in split:
            print(f"  {k}: {' '.join(a[k]) or NONE} / {' '.join(b[k]) or NONE}")


if __name__ == "__main__":
    main(sys.argv[1:])
