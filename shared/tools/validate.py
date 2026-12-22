"""결과 파일 형식 검사기 v0.2

사용법
  python shared/tools/validate.py results/myeongseok/M1_transcript_r1.json
  python shared/tools/validate.py results/myeongseok/*.json

검사하는 것
  - 형식: 평가셋 출력 형식(README 2장) + run 실행 기록
  - 파일 이름: results/<이름>/<회의ID>_<audio|transcript>_r<1~3>.json  (연습용은 results/<이름>/practice/ 아래)
  - 회의 ID가 평가셋에 있는지, 입력 방식이 허용되는지 (M2·M3은 녹음부터만)
  - 담당자가 참석자 명단에 있는지, 기한이 회의 날짜보다 앞서지 않는지
  - 녹음부터(audio)면 화자 이름을 붙인 전사본(같은 이름의 .transcript.txt)이 있는지
  - run.metrics.usage가 있으면 합계 칸(llm_calls, 토큰, cost_usd)이 usage의 합과 같은지

내용이 맞는지(채점)는 검사하지 않습니다. 채점은 평가셋 README 3장을 따릅니다.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from pydantic import ValidationError  # noqa: E402

from shared.schemas.result import Metrics, ResultFile  # noqa: E402

EVAL = ROOT / "shared" / "eval-set"
PRACTICE = {"P1", "P2", "P3"}
AUDIO_ONLY = {"M2", "M3", "P3"}
NAME_RE = re.compile(r"^(?P<mid>[A-Z]\d)_(?P<mode>audio|transcript)_r(?P<trial>[1-3])\.json$")
TRANSCRIPT_LINE = re.compile(r"^\[\d{1,2}:\d{2}(:\d{2})?\]\s*[^:]+:\s*.+$")


def meeting_info(mid: str) -> dict | None:
    p = EVAL / mid / "input.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def check_usage_totals(mt: Metrics) -> list[str]:
    """metrics.usage가 있으면 합계 칸이 usage의 합과 같은지 본다 (CONVENTION C4 "metrics 재는 법")."""
    if not mt.usage:
        return []
    problems: list[str] = []

    def token_sum(field: str) -> int | None:
        vals = [getattr(u, field) for u in mt.usage if getattr(u, field) is not None]
        return sum(vals) if vals else None

    expected = {
        "llm_calls": sum(u.calls for u in mt.usage if u.kind == "llm"),
        "input_tokens": token_sum("input_tokens"),
        "output_tokens": token_sum("output_tokens"),
    }
    for field, want in expected.items():
        got = getattr(mt, field)
        if got != want:
            problems.append(f"metrics.{field}({got})가 usage 합({want})과 다름")

    cost = round(sum(u.cost_usd for u in mt.usage), 6)
    if mt.cost_usd is None or abs(mt.cost_usd - cost) > 1e-6:
        problems.append(f"metrics.cost_usd({mt.cost_usd})가 usage 합({cost})과 다름")

    keys = [(u.step, u.kind, u.provider, u.model, u.type) for u in mt.usage]
    if len(keys) != len(set(keys)):
        problems.append("metrics.usage에 (step, kind, provider, model, type)이 같은 줄이 여러 개: 한 줄로 합쳐 주세요")
    return problems


def check(path: Path) -> bool:
    problems: list[str] = []
    m = NAME_RE.match(path.name)
    if not m:
        problems.append("파일 이름이 규칙과 다름: <회의ID>_<audio|transcript>_r<1~3>.json (예: M1_transcript_r1.json)")

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        r = ResultFile.model_validate(data)
    except json.JSONDecodeError as e:
        print(f"❌ {path}: JSON 문법 오류 ({e})")
        return False
    except ValidationError as e:
        print(f"❌ {path}: 형식 오류 {e.error_count()}건")
        for err in e.errors()[:20]:
            print(f"   - {'.'.join(str(x) for x in err['loc'])}: {err['msg']}")
        return False

    info = meeting_info(r.meeting_id)
    if info is None:
        problems.append(f"평가셋에 없는 회의 ID: {r.meeting_id}")
    else:
        names = {a["name"] for a in info["attendees"]}
        day = date.fromisoformat(info["date"])
        for i, a in enumerate(r.action_items):
            if a.owner is not None and a.owner not in names:
                problems.append(f"action_items[{i}]: 담당자 '{a.owner}' 가 참석자 명단에 없음 (모르면 null)")
            if a.due is not None and a.due < day:
                problems.append(f"action_items[{i}]: 기한 {a.due} 이 회의 날짜 {day} 보다 빠름")

    if m:
        if m["mid"] != r.meeting_id:
            problems.append(f"파일 이름의 회의 ID({m['mid']})와 내용({r.meeting_id})이 다름")
        if m["mode"] != r.input_mode:
            problems.append(f"파일 이름의 입력 방식({m['mode']})과 내용({r.input_mode})이 다름")
        if int(m["trial"]) != r.run.trial:
            problems.append(f"파일 이름의 회차(r{m['trial']})와 run.trial({r.run.trial})이 다름")

    is_practice = r.meeting_id in PRACTICE
    if is_practice != r.run.practice:
        problems.append("연습용(P1~P3) 여부와 run.practice 값이 다름")
    if is_practice and path.parent.name != "practice":
        problems.append("연습용 결과는 results/<이름>/practice/ 아래에 둡니다")
    if r.input_mode == "transcript" and r.meeting_id in AUDIO_ONLY:
        problems.append(f"{r.meeting_id} 는 녹음부터(audio)만 돌립니다 (평가셋 README 1장)")

    if r.input_mode == "audio":
        tpath = path.with_name(path.stem + ".transcript.txt")
        if not tpath.exists():
            problems.append(f"녹음부터 돌린 결과는 화자 이름을 붙인 전사본도 필요: {tpath.name}")
        else:
            lines = [ln for ln in tpath.read_text(encoding="utf-8").splitlines() if ln.strip()]
            bad = [ln for ln in lines if not TRANSCRIPT_LINE.match(ln)]
            if not lines or bad:
                problems.append(f"{tpath.name}: '[시작 시각] 이름: 내용' 형식이 아닌 줄 {len(bad)}개 (예: [03:12] 김도윤: ...)")

    if r.run.finished_at < r.run.started_at:
        problems.append("run.finished_at 이 started_at 보다 이름")

    problems.extend(check_usage_totals(r.run.metrics))

    if problems:
        print(f"❌ {path}: {len(problems)}건")
        for pr in problems:
            print(f"   - {pr}")
        return False
    print(f"✅ {path} 통과")
    return True


def main() -> None:
    files = [Path(p) for p in sys.argv[1:] if p.endswith(".json")]
    if not files:
        sys.exit(__doc__)
    sys.exit(0 if all([check(f) for f in files]) else 1)


if __name__ == "__main__":
    main()
