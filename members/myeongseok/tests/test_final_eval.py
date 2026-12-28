"""최종 평가는 허용 입력만 읽고 설정 변경을 감지하며 외부 등록하지 않습니다."""

import json
from datetime import datetime, timezone
from time import perf_counter

import pytest

from members.myeongseok.src import final_eval
from members.myeongseok.src.workflow import Reply, build_graph


@pytest.mark.parametrize("identity", final_eval.FINAL_IDS)
def test_final_reader_accepts_only_script_and_input(identity):
    meeting, transcript = final_eval.read_final(identity)
    assert meeting.meeting_id == identity
    assert transcript.strip()
    assert "## 대본" not in transcript


@pytest.mark.parametrize("identity", ["M2", "M3", "P1", "../answer.json"])
def test_other_modes_and_path_traversal_are_blocked(identity):
    with pytest.raises(ValueError):
        final_eval.read_final(identity)


def test_manifest_never_includes_answer_or_condition_files():
    files = final_eval.fingerprints()
    assert not any(name.endswith(("answer.json", "conditions.md", "cuts.md")) for name in files)
    assert len(files) == 23


def test_freeze_is_immutable_and_changed_settings_are_detected(tmp_path, monkeypatch):
    manifest = tmp_path / "freeze.json"
    final_eval.freeze(manifest)
    assert final_eval.verify(manifest)
    with pytest.raises(FileExistsError):
        final_eval.freeze(manifest)
    monkeypatch.setattr(final_eval, "fingerprints", lambda root: {"changed": "digest"})
    with pytest.raises(ValueError):
        final_eval.verify(manifest)


def test_final_result_is_not_marked_practice_or_human_approved(tmp_path):
    def extractor(*_):
        return Reply(
            json.dumps({"action_items": [], "decisions": [], "open_items": []}),
            input_tokens=1,
            output_tokens=1,
        )

    output = tmp_path / "S2_transcript_r1.json"
    state = build_graph(extractor, reader=final_eval.read_final).invoke(
        {
            "meeting_id": "S2",
            "trial": 1,
            "output": output,
            "demo": False,
            "practice": False,
            "run_note": "manifest=test",
            "errors": [],
            "started_at": datetime.now(timezone.utc),
            "clock": perf_counter(),
        }
    )
    assert state["passed"]
    assert state["result"].run.practice is False
    assert state["result"].run.final_status == "PLANNED"
    assert "manifest=test" in state["result"].run.notes
