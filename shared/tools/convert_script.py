"""대본(script.md) → 입력 전사본(transcript.json, transcript.txt) + 화자 연결표(speaker_map.json)

대본 형식
  - 참석자 표:  | 이름 | 역할 |
  - 발언 줄:    [U01] 김도윤: 발언 내용

사용법
  python shared/tools/convert_script.py shared/data/M01/script.md \
      --id M01 --date 2027-01-04 --title "봄 신제품 팝업스토어 준비 회의"

결과 (script.md 와 같은 폴더)
  transcript.json   워크플로우 입력. 이름 대신 SPEAKER_1, SPEAKER_2 … (처음 말한 순서대로 번호)
  transcript.txt    사람이 읽기 편한 버전
  speaker_map.json  SPEAKER_n → 이름. 정답지(ground_truth.json)에 옮겨 적는 용도. 워크플로우에 넣지 않음
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from shared.schemas.models import Participant, Segment, Transcript  # noqa: E402

LINE = re.compile(r"^\[(U\d{2,4})\]\s*([^:：]+)[:：]\s*(.+)$")
ROW = re.compile(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|$")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("script")
    p.add_argument("--id", required=True, help="회의 ID. 예: M01")
    p.add_argument("--date", required=True, help="회의 날짜 YYYY-MM-DD")
    p.add_argument("--title", required=True)
    a = p.parse_args()

    src = Path(a.script)
    lines = src.read_text(encoding="utf-8").splitlines()

    roles: dict[str, str] = {}
    for ln in lines:
        m = ROW.match(ln.strip())
        if m and m.group(1) not in ("이름",) and not set(m.group(1)) <= set("-: "):
            roles[m.group(1)] = m.group(2)

    speaker_of: dict[str, str] = {}
    segments: list[Segment] = []
    for ln in lines:
        m = LINE.match(ln.strip())
        if not m:
            continue
        sid, name, text = m.group(1), m.group(2).strip(), m.group(3).strip()
        if name not in speaker_of:
            speaker_of[name] = f"SPEAKER_{len(speaker_of) + 1}"
        segments.append(Segment(id=sid, speaker=speaker_of[name], text=text))

    unknown = set(speaker_of) - set(roles)
    if roles and unknown:
        print(f"⚠️ 참석자 표에 없는 발언자: {unknown}")

    names = list(roles) or list(speaker_of)
    t = Transcript(
        meeting_id=a.id,
        meeting_date=a.date,
        title=a.title,
        participants=[Participant(name=n, role=roles.get(n)) for n in names],
        segments=segments,
    )

    out = src.parent
    (out / "transcript.json").write_text(t.model_dump_json(indent=2), encoding="utf-8")
    txt = [f"# {t.title} ({t.meeting_date})", "참석자: " + ", ".join(names), ""]
    txt += [f"[{s.id}] {s.speaker}: {s.text}" for s in segments]
    (out / "transcript.txt").write_text("\n".join(txt) + "\n", encoding="utf-8")
    smap = {v: k for k, v in speaker_of.items()}
    (out / "speaker_map.json").write_text(json.dumps(smap, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✅ {len(segments)}개 발언, 화자 {len(smap)}명 → {out}/transcript.json, transcript.txt, speaker_map.json")


if __name__ == "__main__":
    main()
