"""공통 형식 검사기.

사용법
  python shared/tools/validate.py results/youngmin_M01_20261223-1630.json   # 실행 결과 검사
  python shared/tools/validate.py shared/data/M01/transcript.json             # 전사본 검사
  python shared/tools/validate.py shared/data/M01/ground_truth.json           # 정답지 검사
  python shared/tools/validate.py results/*.json                              # 여러 개 한 번에

파일 종류는 내용을 보고 자동으로 판단합니다.
실행 결과와 정답지는 같은 회의의 전사본(shared/data/<회의ID>/transcript.json)이 있으면
근거 발언 ID(evidence)와 화자 번호가 실제로 존재하는지도 함께 확인합니다.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from pydantic import ValidationError  # noqa: E402

from shared.schemas.models import GroundTruth, RunResult, RunStatus, Transcript  # noqa: E402


def kind_of(data: dict) -> str:
    if "segments" in data:
        return "transcript"
    if "case_type" in data:
        return "ground_truth"
    return "run_result"


def load_transcript(meeting_id: str) -> Transcript | None:
    p = ROOT / "shared" / "data" / meeting_id / "transcript.json"
    return Transcript.model_validate_json(p.read_text(encoding="utf-8")) if p.exists() else None


def cross_check(obj, transcript: Transcript) -> list[str]:
    """근거 발언 ID·화자 번호·담당자 이름이 전사본과 맞는지."""
    seg_ids = {s.id for s in transcript.segments}
    speakers = {s.speaker for s in transcript.segments}
    names = {p.name for p in transcript.participants}
    problems: list[str] = []

    def ev(where: str, evidence: list[str]) -> None:
        for e in evidence:
            if e not in seg_ids:
                problems.append(f"{where}: 근거 발언 {e} 가 전사본에 없음")

    if isinstance(obj, RunResult):
        if obj.prediction is None:
            return problems
        smap, agendas, actions, nexts = (obj.prediction.speaker_map, obj.prediction.agenda_items,
                                         obj.prediction.action_items, obj.prediction.next_agenda)
    else:
        smap, agendas, actions, nexts = obj.speaker_map, obj.agenda_items, obj.action_items, obj.next_agenda

    for k, v in smap.items():
        if k not in speakers:
            problems.append(f"speaker_map: {k} 는 전사본에 없는 화자 번호")
        if v not in names and v != "미상":
            problems.append(f"speaker_map: '{v}' 는 참석자 명단에 없음 (모르면 '미상')")
    for i, a in enumerate(agendas):
        ev(f"agenda_items[{i}]", a.evidence)
    for i, t in enumerate(actions):
        ev(f"action_items[{i}]", t.evidence)
        if t.assignee and t.assignee not in names:
            problems.append(f"action_items[{i}]: 담당자 '{t.assignee}' 가 참석자 명단에 없음")
        if t.due_date and t.due_date < transcript.meeting_date:
            problems.append(f"action_items[{i}]: 마감일 {t.due_date} 이 회의 날짜보다 이전")
    for i, n in enumerate(nexts):
        ev(f"next_agenda[{i}]", n.evidence)
    return problems


def logic_check(r: RunResult) -> list[str]:
    """상태와 내용이 서로 맞는지 (흔한 실수 위주)."""
    problems: list[str] = []
    if r.finished_at < r.started_at:
        problems.append("finished_at 이 started_at 보다 이름")
    if r.final_status == RunStatus.SUCCEEDED and not (r.approval and r.approval.decision == "approve"):
        problems.append("SUCCEEDED 인데 승인 기록(approval.decision=approve)이 없음")
    if r.final_status == RunStatus.REJECTED and any(e.status == "ok" for e in r.effects):
        problems.append("REJECTED 인데 성공한 외부 변경(effects.status=ok)이 있음")
    if r.final_status == RunStatus.COMPENSATED and any(e.status == "ok" and e.action != "notify" for e in r.effects):
        problems.append("COMPENSATED 인데 되돌리지 않은 변경(status=ok)이 남아 있음")
    if r.final_status in (RunStatus.FAILED, RunStatus.MANUAL_REQUIRED) and not r.errors:
        problems.append(f"{r.final_status.value} 인데 errors 가 비어 있음")
    m = r.metrics
    if m.auto_seconds is not None and m.total_seconds is not None and m.auto_seconds > m.total_seconds:
        problems.append("auto_seconds 가 total_seconds 보다 큼")
    return problems


def check(path: Path) -> bool:
    if path.name == "speaker_map.json":
        print(f"⏭️  {path}: 변환기가 만든 참고 파일이라 검사하지 않음")
        return True
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        print(f"❌ {path}: JSON 문법 오류 ({e})")
        return False

    kind = kind_of(data)
    model = {"transcript": Transcript, "ground_truth": GroundTruth, "run_result": RunResult}[kind]
    try:
        obj = model.model_validate(data)
    except ValidationError as e:
        print(f"❌ {path} [{kind}]: 형식 오류 {e.error_count()}건")
        for err in e.errors()[:20]:
            loc = ".".join(str(x) for x in err["loc"])
            print(f"   - {loc}: {err['msg']}")
        return False

    problems: list[str] = []
    if kind != "transcript":
        t = load_transcript(obj.meeting_id)
        if t is None:
            print(f"   (참고) shared/data/{obj.meeting_id}/transcript.json 이 없어 근거 발언 확인은 건너뜀")
        else:
            problems += cross_check(obj, t)
    if kind == "run_result":
        problems += logic_check(obj)

    if problems:
        print(f"❌ {path} [{kind}]: 내용 오류 {len(problems)}건")
        for pr in problems:
            print(f"   - {pr}")
        return False
    print(f"✅ {path} [{kind}] 통과")
    return True


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    results = [check(Path(p)) for p in sys.argv[1:]]
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
