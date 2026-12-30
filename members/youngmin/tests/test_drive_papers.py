"""회의별 폴더 시험: 폴더와 파일의 이름, 큰 녹음 나눠 올리기, 등록 뒤의 전사본과 회의록. (네트워크 없음)"""
import unicodedata

import pytest

from meeting_note_agent import audit, papers
from meeting_note_agent.registration import Unclear
from meeting_note_agent.slack_door import SlackDoor
from meeting_note_agent.transcript import load_eval_meeting, parse_transcript

from test_slack import BOSS, CHANNEL, FakeSlack, World as SlackWorld
from test_tools import World

MEETING = {"title": "스키마 검토 회의", "date": "2026-12-22", "attendees": [{"name": "가나", "role": "팀장 (결정권자)"}, {"name": "다라", "role": ""}]}
PIECE = "PUT /upload/drive/v3/files"
TEXT_UPLOAD = "POST /upload/drive/v3/files"


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.mark.parametrize("title, names", [
    ("스키마 검토 회의", ["스키마 검토 회의.m4a", "스키마 검토 전사본 transcript.md", "스키마 검토 회의록.md"]),
    ("채용 인터뷰", ["채용 인터뷰.m4a", "채용 인터뷰 전사본 transcript.md", "채용 인터뷰 회의록.md"]),
    ("주간회의", ["주간회의.m4a", "주간 전사본 transcript.md", "주간 회의록.md"]),
    ("회의", ["회의.m4a", "전사본 transcript.md", "회의록.md"]),
])
def test_names_follow_the_folder(title, names):
    folder = papers.folder_name({**MEETING, "title": title})
    made = lambda name: [papers.file_name(name, k, s) for k, s in (("original", ".m4a"), ("transcript", ".md"), ("minutes", ".md"))]
    assert folder == f"2026-12-22 {title}" and made(folder) == [f"261222 {n}" for n in names]
    #: 이름이 겹친 회의는 세 파일의 끝에도 (2) 가 붙는다.
    assert made(folder + " (2)") == [f"261222 {n.rsplit('.', 1)[0]} (2).{n.rsplit('.', 1)[1]}" for n in names]


@pytest.mark.parametrize("stem, title, day", [
    ("2026-12-22 스키마 검토 회의", "스키마 검토 회의", "2026-12-22"),
    ("261222 스키마 검토 회의 (2)", "스키마 검토 회의", "2026-12-22"),
    ("2026-12-22_스키마 검토 회의", "스키마 검토 회의", "2026-12-22"),
    (unicodedata.normalize("NFD", "261222 스키마 검토 회의"), "스키마 검토 회의", "2026-12-22"),
    ("스키마 검토 회의 (2)", "스키마 검토 회의 (2)", None),
    ("991399 품번 확인", "991399 품번 확인", None),
    ("2026-12-22", "2026-12-22", None),
])
def test_file_name_gives_the_title_and_the_day(stem, title, day):
    assert papers.read_name(stem) == (title, day)


def test_file_named_like_the_folder_fills_the_window_and_every_title(tmp_path):
    world = SlackWorld(tmp_path)
    world.upload(name="2027-02-01 회식 준비.md")
    world.click("open_accept", world.last_button("open_accept"))
    blocks = {b.get("block_id"): b for b in world.slack.calls("views.open")[-1]["view"]["blocks"]}
    title, day = blocks["title"]["element"]["initial_value"], blocks["date"]["element"]["initial_date"]
    assert (title, day) == ("회식 준비", "2027-02-01")
    meeting = {**MEETING, "title": title, "date": day}
    minutes = papers.minutes_md(meeting, {"decisions": [], "action_items": [], "open_items": []}, "승인", None)
    assert minutes.startswith("# 2027-02-01 회식 준비\n") and papers.folder_name(meeting) == "2027-02-01 회식 준비"


def test_renamed_folder_still_gives_names():
    assert papers.file_name("12월 검토", "minutes", ".md") == "12월 검토 회의록.md"


def test_transcript_has_chosen_names_and_can_be_read_again():
    utterances, unread = parse_transcript("[00:12] 화자 1: 시작합시다\n화자 2: 네")
    text = papers.transcript_md(MEETING, [{**u, "speaker": n} for u, n in zip(utterances, ["가나", "다라"])])
    assert text == "## 2026-12-22 스키마 검토 회의\n\n[00:12] 가나: 시작합시다\n\n다라: 네\n"
    again, unread = parse_transcript(text)
    assert unread == 0 and [(u["speaker"], u["text"], u.get("time")) for u in again] == [("가나", "시작합시다", "00:12"), ("다라", "네", None)]


def test_time_changes_nothing_for_the_eval_set():
    _, utterances = load_eval_meeting("P1")
    assert all(set(u) == {"no", "speaker", "text"} for u in utterances)


def test_minutes_say_what_was_approved():
    draft = {
        "decisions": [{"text": "표를 둘로 나눈다"}], "open_items": [],
        "action_items": [
            {"task": "표 고치기", "owner": "다라", "due": "2026-12-24", "status": "확정", "evidence": "제가 고칠게요"},
            {"task": "검토 요청", "owner": None, "due": None, "status": "확인 필요", "evidence": ""},
        ],
    }
    text = papers.minutes_md(MEETING, draft, "2026-12-22T15:00:00+09:00", "https://n/1")
    assert "- 참석자: 가나, 다라\n- 결정권자: 가나\n- 승인: 2026-12-22T15:00:00+09:00" in text and "[Notion](https://n/1)" in text
    assert "- 표 고치기 — 담당 다라 · 기한 2026-12-24\n  > 제가 고칠게요\n- 검토 요청 — 담당 없음 · 기한 없음 · 확인 필요\n\n## 미결" in text
    assert "- 표를 둘로 나눈다" in text and text.endswith("## 미결\n\n없음\n")


def files(world):
    return {f["appProperties"]["meetingNotes"]: f for f in world.net.files.values()}


def approve(world, key="m_1"):
    run = world.intake(key)
    world.service.decide(run["run_id"], "U0BOSS", "approve", run["draft_version"])
    return run["run_id"]


def test_papers_are_filed_once_after_registration(world):
    run = world.intake()
    assert world.service.file_papers(run["run_id"]) is None and len(files(world)) == 3
    world.service.decide(run["run_id"], "U0BOSS", "approve", run["draft_version"])
    for _ in range(2):
        assert world.service.file_papers(run["run_id"], "https://n/1") is None
    made = files(world)
    assert list(made) == ["folder", "m_1_folder", "m_1", "m_1_transcript", "m_1_minutes"]
    assert {made[k]["parents"][0] for k in ("m_1", "m_1_transcript", "m_1_minutes")} == {"f1"}
    state = world.service.review(run["run_id"])
    assert state["draft"]["action_items"][0]["task"] in made["m_1_minutes"]["content"] and "https://n/1" in made["m_1_minutes"]["content"]
    assert state["utterances"][0]["text"] in made["m_1_transcript"]["content"]
    #: 감사 기록에는 넣었다는 것만 남고 회의의 글은 없다.
    assert state["utterances"][0]["text"] not in audit.path_for(world.path).read_text()


def test_rejected_meeting_keeps_only_the_original(world):
    run = world.intake()
    world.service.decide(run["run_id"], "U0BOSS", "reject", run["draft_version"])
    assert world.service.file_papers(run["run_id"]) is None and len(files(world)) == 3


def test_undone_registration_has_no_papers(world):
    world.net.trouble["POST /calendar/v3/calendars/*/events"] = [400]
    run_id = approve(world)
    assert world.store.get_run(run_id)["status"] == "COMPENSATED"
    assert world.service.file_papers(run_id) is None and len(files(world)) == 3


def test_unknown_notice_still_files_papers(world):
    run = world.intake()
    #: 승인자에게 가는 DM 도 알림이다. 답을 못 받으면 등록은 끝났고 알림만 모르는 회의가 된다.
    world.dm.error = TimeoutError()
    world.service.decide(run["run_id"], "U0BOSS", "approve", run["draft_version"])
    assert world.store.get_run(run["run_id"])["status"] == "MANUAL_REQUIRED"
    assert world.service.file_papers(run["run_id"]) is None and len(files(world)) == 5


@pytest.mark.parametrize("trouble, said", [([403], "403"), (["dropped", "dropped"], "답을 받지 못함")])
def test_papers_that_fail_do_not_undo_anything(world, trouble, said):
    run_id = approve(world)
    world.net.trouble[TEXT_UPLOAD] = trouble
    assert said in world.service.file_papers(run_id) and world.store.get_run(run_id)["status"] == "SUCCEEDED"
    world.service.archive = lambda *a: 1 / 0
    assert world.service.file_papers(run_id) == "알 수 없는 오류"


def test_closing_message_tells_what_was_not_filed(world, monkeypatch):
    slack = FakeSlack()
    door = SlackDoor(world.service, slack, CHANNEL, {BOSS}, link=lambda page: "https://n/1")
    given = []
    monkeypatch.setattr(world.service, "file_papers", lambda run_id, link: given.append(link) or "403 <자리 없음>")
    door.announce(approve(world))
    said = slack.calls("chat.postMessage")[-1]["text"]
    assert given == ["https://n/1"] and "등록했습니다" in said and "넣지 못했습니다 (403 &lt;자리 없음&gt;). 등록은 그대로입니다" in said
    monkeypatch.setattr(world.service, "file_papers", lambda run_id, link: None)
    door.announce(approve(world, "m_2"))
    assert "넣지 못했습니다" not in slack.calls("chat.postMessage")[-1]["text"]


SOUND = bytes(range(256)) * 80_000  # 약 20MB. 세 토막이다


def record(world, tmp_path, key="m_9"):
    path = tmp_path / "a.m4a"
    path.write_bytes(SOUND)
    return world.drive.save(key, "original", MEETING, path, ".m4a")


@pytest.mark.parametrize("trouble", [[], ["lost"], ["dropped"], [503], [None, "lost"], [None, None, "lost"], [None, 503, 503]])
def test_recording_arrives_whole(world, tmp_path, trouble):
    world.net.trouble[PIECE] = trouble
    record(world, tmp_path)
    file = files(world)["m_9"]
    assert file["content"] == SOUND and file["name"] == "261222 스키마 검토 회의.m4a" and len(files(world)) == 3


def test_only_the_missing_part_is_sent_again(world, tmp_path):
    #: 구글은 보낸 토막을 다 받지 않을 수 있다. 받았다고 한 다음부터 보낸다.
    world.net.short = 1_000_000
    record(world, tmp_path)
    assert files(world)["m_9"]["content"] == SOUND


def test_expired_place_starts_over_once(world, tmp_path):
    world.net.trouble[PIECE] = [None, 404]
    record(world, tmp_path)
    assert files(world)["m_9"]["content"] == SOUND
    world.net.trouble[PIECE] = [404, 404]
    with pytest.raises(Unclear, match="자리가 없어짐"):
        record(world, tmp_path, "m_8")


def test_broken_line_does_not_go_on_forever(world, tmp_path):
    world.net.trouble[PIECE] = ["dropped"] * 100
    with pytest.raises(Unclear, match="자꾸 끊김"):
        record(world, tmp_path)
    assert 10 < world.net.count(PIECE) < 40 and "m_9" not in files(world)


def test_far_apart_stumbles_do_not_add_up(world, tmp_path, monkeypatch):
    #: 긴 녹음은 가끔 끊긴다. 그사이 나아갔으면 끊긴 횟수를 처음부터 센다. 아래는 토막 스무 개가 저마다 한 번씩 가지 않은 때다.
    monkeypatch.setattr("meeting_note_agent.gdrive._CHUNK", 1 << 20)
    world.net.trouble[PIECE] = ["dropped", None, None] * 20
    record(world, tmp_path)
    assert files(world)["m_9"]["content"] == SOUND and max(world.slept) <= 4


def heard(world, path):
    """받아쓰기가 끝난 녹음을 접수했다."""
    meeting, utterances = load_eval_meeting("P1")
    intake = {"channel": "C", "thread_ts": "1.0", "file_name": "올린 녹음.M4A", "content": "화자 1: 네"}
    run_id = world.store.create_run("m_5", "U0BOSS", {"meeting": meeting, "utterances": utterances, "absent_recipients": [], "contacts": {}}, intake, {"path": str(path), "state": "done"})
    world.service.proceed(run_id)
    return world.store.get_run(run_id)


def test_recorded_meeting_archives_the_sound_not_the_words(world, tmp_path):
    path = tmp_path / "a.m4a"
    path.write_bytes(b"sound")
    run = heard(world, path)
    file = files(world)["m_5"]
    assert run["status"] == "WAITING_APPROVAL" and file["content"] == b"sound" and file["name"].endswith(".m4a")


def test_missing_sound_makes_no_draft(world, tmp_path):
    run = heard(world, tmp_path / "없음.m4a")
    assert run["status"] == "FAILED" and "녹음 파일이 이 컴퓨터에 없습니다" in run["reason"]
    #: 초안이 없는 회의의 끝 안내도 문제없이 나간다.
    assert world.service.file_papers(run["run_id"]) is None


def test_quote_in_a_title_does_not_break_the_search(world):
    meeting = {**MEETING, "title": "민's \\ 회의"}
    for key in ("m_1", "m_2"):
        world.drive.save(key, "original", meeting, "글")
    assert files(world)["m_1_folder"]["name"] == "2026-12-22 민's \\ 회의" and files(world)["m_2_folder"]["name"] == "2026-12-22 민's \\ 회의 (2)"


def test_new_title_goes_by_the_first_folder(world):
    #: 거절한 뒤 제목을 고쳐 다시 접수해도 한 폴더 안의 이름은 갈라지지 않는다.
    world.drive.save("m_1", "original", MEETING, "글")
    world.drive.save("m_1", "minutes", {**MEETING, "title": "다른 제목"}, "글")
    assert files(world)["m_1_minutes"]["name"] == "261222 스키마 검토 회의록.md" and len(files(world)) == 4
