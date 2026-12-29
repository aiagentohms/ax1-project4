"""채점의 셈. 정답은 지어낸 것이고 평가셋을 열지 않는다."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location("score", Path(__file__).parents[1] / "scoring" / "score.py")
score = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(score)

GOLD = [
    {"id": "A1", "owner": "가", "due": "2027-01-02", "status": "확정"},
    {"id": "A2", "owner": None, "due": None, "status": "확인 필요"},
    {"id": "A3", "owner": "나", "due": None, "status": "확정"},
]


def _item(owner, due, status="확정"):
    return {"owner": owner, "due": due, "status": status}


def test_담당자와_기한까지_맞아야_완전_정답이다():
    got = score.grade([_item("가", "2027-01-02"), _item(None, None), _item("나", "2027-01-05")], GOLD, [["A1"], ["A2"], ["A3"]])
    assert (got["같은 할 일"], got["완전 정답"], got["기한 틀림"], got["상태 맞음"]) == (3, 2, 1, 2)


def test_정답_하나를_둘로_쪼개면_하나만_맞고_나머지는_지어낸_것이다():
    got = score.grade([_item("다", None), _item("가", "2027-01-02"), _item("라", None)], GOLD, [["A1"], ["A1"], []])
    assert (got["낸 것"], got["완전 정답"], got["지어냄"], got["빠뜨림"], got["담당자 틀림"]) == (3, 1, 2, 2, 0)
