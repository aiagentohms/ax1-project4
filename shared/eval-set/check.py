"""대본과 정답표가 서로 맞는지 검사한다. 파일을 고친 뒤 실행: python3 check.py"""
import datetime as dt, json, pathlib, re

ROOT = pathlib.Path(__file__).parent
utter = {}


def load(p):
    return json.loads(p.read_text(encoding="utf-8"))


for s in sorted(ROOT.glob("*/script.md")):
    mid, text = s.parent.name, s.read_text(encoding="utf-8")
    rows = re.findall(r"^\[(U\d+)\] (\S+): (.+)$", text, re.M)
    u = utter[mid] = {n: (who, said) for n, who, said in rows}
    info = load(s.parent / "input.json")
    names = {a["name"] for a in info["attendees"]}
    day = dt.date.fromisoformat(info["date"])
    assert info["meeting_id"] == mid, mid
    assert [n for n, *_ in rows] == [f"U{i:02d}" for i in range(1, len(rows) + 1)], f"{mid}: 발화 번호가 이어지지 않음"
    assert {who for _, who, _ in rows} == names, f"{mid}: 대본의 이름과 참석자 명단이 다름"
    roles = dict(re.findall(r"^\| (\S+) \| (.+?) \|$", text, re.M))
    assert all(roles[a["name"]] == a["role"] for a in info["attendees"]), f"{mid}: 역할이 input.json과 다름"
    for n, (_, said) in u.items():
        for m, d, w in re.findall(r"(\d+)월 (\d+)일 (.)요일", said):
            assert "월화수목금토일"[dt.date(day.year, int(m), int(d)).weekday()] == w, f"{mid} {n}: 요일이 틀림"

    ans_file = s.parent / "answer.json"
    if not ans_file.exists():
        continue
    ans = load(ans_file)
    assert ans["meeting_id"] == mid, mid
    for key, items in ans.items():
        for x in items if isinstance(items, list) else []:
            assert x["evidence"] and all(e in u for e in x["evidence"]), f"{mid} {key}: 없는 발화 {x}"
    for x in ans["action_items"]:
        where, said = f"{mid} {x['id']}", " ".join(u[e][1] for e in x["evidence"])
        assert x["status"] in ("확정", "확인 필요"), where
        assert x["must_include"], where
        if x["status"] == "확정":
            assert x["owner"] in {u[e][0] for e in x["evidence"]}, f"{where}: 담당자가 근거 발화를 하지 않음"
        if x["due"]:
            due = dt.date.fromisoformat(x["due"])
            assert due >= day, f"{where}: 기한이 회의보다 빠름"
            if "due_text" not in x:  # 번복된 회의에서는 근거의 맨 앞 날짜가 마지막 결정이다
                said = next((u[e][1] for e in x["evidence"] if re.search(r"\d+월 \d+일", u[e][1])), "")
            assert x.get("due_text", f"{due.month}월 {due.day}일") in said, f"{where}: 기한이 근거 발화에 없음"

keys = []
for mid in ("M1", "L1", "L2"):
    ans = load(ROOT / mid / "answer.json")
    keys.append([[{k: v for k, v in x.items() if k != "evidence"} for x in ans[s]] for s in ("action_items", "decisions", "open_items")])
assert keys[0] == keys[1] == keys[2], "M1, L1, L2의 정답이 서로 다름"

for c in sorted(ROOT.glob("*/conditions.md")):
    u = utter["P2" if c.parent.name == "P3" else "M1"]
    for nxt, prev, part in re.findall(r"^\| (U\d+) \| (U\d+) \| 「(.+?)」", c.read_text(encoding="utf-8"), re.M):
        assert part in u[prev][1] and int(nxt[1:]) == int(prev[1:]) + 1, f"{c.parent.name} {nxt}: 겹치는 말이 대본과 다름"

print("이상 없음:", ", ".join(f"{m}({len(u)}발화)" for m, u in utter.items()))
