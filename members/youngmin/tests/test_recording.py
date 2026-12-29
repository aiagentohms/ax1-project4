"""녹음 받기 시험: 가짜 Slack 에 녹음을 올리고, 가짜 전사 서비스가 받아쓴 글이 승인 메시지까지 가는지 본다. (네트워크 없음)"""
import hashlib
import io
import json
from types import SimpleNamespace

import pytest

from meeting_note_agent import audit, config, slack_door, slack_view as view
from meeting_note_agent.recorder import Recorder, in_background
from meeting_note_agent.registration import Refused, Unclear
from meeting_note_agent.rtzr import Rtzr
from meeting_note_agent.slack_door import SlackDoor, open_recorder
from meeting_note_agent.stt import Line

from test_slack import BOSS, CHANNEL, DEPUTY, MEMBER, OTHER, World, pick

SAID = [Line(0, "0", "식당 예약은 제가 할게요."), *(Line(n, "1", "네 부탁드려요.") for n in range(1, 13))]


class FakeSTT:
    """맡은 것을 적어 두고, 시험이 정해 준 답이나 오류를 낸다."""

    name, model, suffixes, max_bytes = "fake", "fake-1", frozenset({".m4a", ".mp4"}), 100

    def __init__(self):
        self.submitted, self.fetched, self.refuse, self.answer = [], [], None, SAID

    def submit(self, path, names=()):
        self.submitted.append((path.read_bytes(), list(names)))
        if self.refuse:
            raise self.refuse
        return f"job-{len(self.submitted)}"

    def fetch(self, job):
        self.fetched.append(job)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class Booth(World):
    """녹음도 받는 봇. held 를 켜면 받아쓰기를 미뤄 두었다가 시험이 원할 때 돌린다."""

    def __init__(self, tmp_path, stt=None):
        super().__init__(tmp_path)
        self.stt, self.waiting, self.held = stt or FakeSTT(), [], False
        #: 화자마다 잘라 낸 소리. 진짜로 자르는 것은 test_voices.py 가 본다.
        self.clips = {}
        self.recorder = Recorder(self.store, self.stt, tmp_path / "recordings", self._spawn)
        self.door = SlackDoor(self.service, self.slack, CHANNEL, {BOSS, DEPUTY}, recorder=self.recorder, fetch_to=self._save, cut=lambda path, utterances: self.clips)
        self.app._listeners.clear()
        self.door.register(self.app)
        self.sound = b"sound"

    def _spawn(self, work, *args):
        self.waiting.append((work, args)) if self.held else work(*args)

    def _save(self, url, token, path, size):
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(self.sound, Exception):
            path.write_bytes(b"half")
            raise self.sound
        path.write_bytes(self.sound)
        return hashlib.sha256(self.sound).hexdigest()

    def record(self, name="주간 회의.m4a", size=5, **more):
        real = self.slack.api_call
        self.slack.api_call = lambda method, **kw: (self.slack.file.update({"size": size, **more}) if method == "files.info" else None) or real(method, **kw)
        self.upload(name=name)
        self.slack.api_call = real

    def shown(self):
        """접수 메시지의 마지막 모양: (글, 버튼 이름들)."""
        last = [a["blocks"] for m, a in self.slack.sent if m in ("chat.postMessage", "chat.update") and a.get("blocks")][-1]
        return "\n".join(b["text"]["text"] for b in last if b["type"] == "section"), [e["text"]["text"] for b in last if b["type"] == "actions" for e in b["elements"]]

    def files(self):
        return sorted(p.name for p in self.recorder.folder.glob("*"))


@pytest.fixture
def booth(tmp_path):
    return Booth(tmp_path)


def test_from_recording_to_approval(booth):
    booth.record()
    run_id = booth.last_button("transcribe")
    #: 누르기 전에는 아무것도 나가지 않는다.
    assert booth.stt.submitted == [] and booth.shown()[1] == ["받아쓰기 시작", "접수 안 함"]
    booth.click("transcribe", run_id, user=OTHER)
    assert booth.stt.submitted == [] and "누를 수 있는 사람이 아닙니다" in booth.slack.calls("chat.postEphemeral")[-1]["text"]

    booth.click("transcribe", run_id)
    assert booth.stt.submitted == [(b"sound", ["구성원", "김보스"])]
    text, buttons = booth.shown()
    assert "화자 1, 화자 2" in text and buttons == ["접수", "접수 안 함"]
    assert f"<@{BOSS}> 님, 다 받아썼습니다" in booth.slack.said() and booth.status(run_id) == "RECEIVED"

    booth.click("open_accept", run_id)
    hints = [b["hint"]["text"] for b in booth.slack.calls("views.open")[0]["view"]["blocks"] if b.get("block_id", "").startswith("who:")]
    assert "식당 예약은 제가 할게요" in hints[0]
    assert booth.accept(**{"who:0": pick(MEMBER), "who:1": pick(BOSS), "name:0": {"value": "나래"}, "name:1": {"value": "본혁"}}) == {}
    assert booth.status(run_id) == "WAITING_APPROVAL"
    asked = json.dumps([a["blocks"] for m, a in booth.slack.sent if a.get("blocks")][-1], ensure_ascii=False)
    #: 받아쓴 글의 화자는 접수 창에 적은 이름이 된다. Slack 의 이름(구성원 · 김보스)이 아니다.
    material = json.loads(booth.store.get_run(run_id)["material"])
    assert {u["speaker"] for u in material["utterances"]} == {"나래", "본혁"} and material["contacts"] == {"나래": MEMBER, "본혁": BOSS}
    assert "받아쓴 글로 만든 초안" in asked and booth.files() == [f"{booth.store.get_run(run_id)['meeting_key']}.m4a"]

    booth.click("approve", booth.last_button("approve"))
    assert booth.status(run_id) == "SUCCEEDED" and booth.files() == []
    rows = [(r["tool"], r["action"], r["result"]) for r in audit.read(audit.path_for(booth.store.path)) if r["event"] == "tool"]
    assert rows[:2] == [("stt", "submit", "ok"), ("stt", "receive", "ok")]
    assert "식당" not in audit.path_for(booth.store.path).read_text()


def test_transcripts_are_not_marked_as_heard(world_text):
    assert "받아쓴 글로 만든 초안" not in world_text


@pytest.fixture
def world_text(tmp_path):
    w = World(tmp_path)
    w.upload()
    w.accept()
    return json.dumps([a.get("blocks") for _, a in w.slack.sent], ensure_ascii=False)


def test_two_presses_send_once(booth):
    booth.record()
    run_id, booth.held = booth.last_button("transcribe"), True
    booth.click("transcribe", run_id)
    #: 보내는 동안에는 시작 버튼이 없다.
    text, buttons = booth.shown()
    assert "녹음을 전사 서비스로 보내는 중입니다" in text and buttons == ["접수 안 함"]
    booth.click("transcribe", run_id, user=DEPUTY)
    assert len(booth.waiting) == 1 and "이미 받아쓰고 있거나" in booth.slack.calls("chat.postEphemeral")[-1]["text"]


def test_recordings_we_do_not_take(booth):
    booth.record(name="회의.ogg")
    assert "받을 수 없는 녹음 형식" in booth.slack.said()
    booth.record(size=101)
    assert "너무 큽니다" in booth.slack.said()
    before = len(booth.slack.calls("chat.postMessage"))
    booth.record(is_external=True)
    assert len(booth.slack.calls("chat.postMessage")) == before
    booth.sound = OSError("끊김")
    booth.record()
    assert "녹음을 내려받지 못했습니다" in booth.shown()[0] and booth.files() == [] and booth.store.unannounced() == []


def test_every_format_the_service_takes_gets_an_answer():
    #: 여기에 없는 확장자는 봇이 아무 말 없이 지나친다. 받을 수 있다고 적힌 형식이 빠지면 안 된다.
    assert Rtzr.suffixes <= slack_door._RECORDINGS


def test_same_recording_is_one_meeting_and_is_heard_once(booth):
    booth.record()
    first = booth.last_button("transcribe")
    booth.record(name="다른 이름.mp4")
    assert "이미 접수됐거나" in booth.shown()[0] and len(booth.files()) == 1
    booth.click("transcribe", first)
    booth.click("decline", first)
    assert booth.status(first) == "REJECTED" and booth.files() == []
    #: 거절한 뒤 다시 올리면 전에 받아쓴 글로 바로 접수를 묻는다.
    booth.record()
    again = booth.last_button("open_accept")
    assert again != first and booth.shown()[1] == ["접수", "접수 안 함"] and len(booth.stt.submitted) == 1
    assert "화자 1, 화자 2" in booth.shown()[0]


@pytest.mark.parametrize("trouble, words, jobs", [
    ({"refuse": Refused("사용량을 다 썼습니다")}, "사용량을 다 썼습니다", 2),
    ({"refuse": Unclear("답을 받지 못함")}, "한 번 더 들 수 있습니다", 2),
    ({"answer": Refused("읽을 수 없는 녹음")}, "읽을 수 없는 녹음", 2),
    ({"answer": [Line(0, "0", " ")]}, "말소리를 찾지 못했습니다", 1),
    ({"answer": ValueError("모르는 오류")}, "받아쓰다 오류가 났습니다", 1),
])
def test_failure_says_why_and_can_be_tried_again(booth, trouble, words, jobs):
    booth.record()
    run_id = booth.last_button("transcribe")
    vars(booth.stt).update(trouble)
    booth.click("transcribe", run_id)
    text, buttons = booth.shown()
    assert words in text and buttons == ["다시 받아쓰기", "접수 안 함"] and "받아쓰지 못했습니다" in booth.slack.said()
    booth.stt.refuse, booth.stt.answer = None, SAID
    booth.click("transcribe", run_id)
    #: 작업이 저쪽에 남아 있을 때만 새로 맡기지 않는다.
    assert booth.shown()[1] == ["접수", "접수 안 함"] and len(booth.stt.submitted) == jobs


def test_slow_job_keeps_its_number(booth, monkeypatch):
    monkeypatch.setattr("meeting_note_agent.recorder.wait", lambda stt, job: (_ for _ in ()).throw(Unclear("전사가 한 시간 안에 끝나지 않음")))
    booth.record()
    run_id = booth.last_button("transcribe")
    booth.click("transcribe", run_id)
    assert "이어서 묻습니다" in booth.shown()[0] and booth.store.recording(run_id)["job"] == "job-1"
    monkeypatch.undo()
    booth.click("transcribe", run_id)
    assert len(booth.stt.submitted) == 1 and booth.stt.fetched == ["job-1"]


def test_restart_goes_on_with_the_same_job(tmp_path):
    booth = Booth(tmp_path)
    booth.record()
    run_id, booth.held = booth.last_button("transcribe"), True
    booth.click("transcribe", run_id)
    #: 작업 번호를 받기 전에 꺼졌다: 스스로 다시 보내지 않고 사람에게 묻는다.
    after = Booth(tmp_path)
    after.recorder.resume()
    for r in after.store.unannounced():
        after.door.announce(r)
    assert after.stt.submitted == [] and "맡겨졌는지 알 수 없습니다" in after.shown()[0]

    #: 번호를 받은 뒤에 꺼졌다: 같은 번호로 이어 받는다.
    after.store.move_recording(run_id, ("failed",), "running", job="job-9", service="fake")
    last = Booth(tmp_path)
    last.recorder.resume()
    assert last.stt.submitted == [] and last.stt.fetched == ["job-9"] and last.shown()[1] == ["접수", "접수 안 함"]


def test_screen_follows_each_step_and_calls_once(booth):
    booth.record()
    run_id, seen = booth.last_button("transcribe"), []
    booth.stt.fetch = lambda job: seen.append(booth.shown()) or SAID
    booth.click("transcribe", run_id)
    assert "받아쓰는 중입니다" in seen[0][0] and seen[0][1] == ["접수 안 함"]
    #: 시킨 사람은 끝났을 때 한 번만 부른다.
    assert booth.slack.said().count(f"<@{BOSS}> 님") == 1


def test_job_of_another_service_is_not_asked(booth):
    booth.record()
    run_id = booth.last_button("transcribe")
    booth.store.move_recording(run_id, ("waiting",), "running", job="job-9", service="옛 서비스")
    booth.recorder.resume()
    assert booth.stt.fetched == [] and booth.store.recording(run_id)["state"] == "failed"


def test_declined_while_transcribing_stays_closed(booth):
    booth.record()
    run_id = booth.last_button("transcribe")
    said = []

    def fetch(job):
        booth.click("decline", run_id)
        said.append(booth.slack.calls("chat.postMessage") + booth.slack.calls("chat.update"))
        return SAID

    booth.stt.fetch = fetch
    booth.click("transcribe", run_id)
    #: 받아쓴 글은 다음에 다시 올릴 때 쓰려고 남기지만, 끝난 회의의 화면은 건드리지 않는다.
    assert booth.status(run_id) == "REJECTED" and booth.store.recording(run_id)["state"] == "done"
    assert booth.slack.calls("chat.postMessage") + booth.slack.calls("chat.update") == said[0] and "접수하지 않았습니다" in booth.shown()[0]


def test_missing_file_says_to_upload_again(booth):
    booth.record()
    run_id = booth.last_button("transcribe")
    booth.recorder.drop(run_id)
    booth.click("transcribe", run_id)
    assert "이 컴퓨터에 없습니다" in booth.shown()[0]


def test_too_many_voices_do_not_open_the_window(booth):
    booth.stt.answer = [Line(n, str(n), "네") for n in range(view.MAX_SPEAKERS + 1)]
    booth.record()
    run_id = booth.last_button("transcribe")
    booth.click("transcribe", run_id)
    booth.click("open_accept", run_id)
    assert booth.slack.calls("views.open") == [] and "명을 넘게" in booth.slack.calls("chat.postEphemeral")[-1]["text"]


def test_names_are_a_help_not_a_need(booth, monkeypatch):
    booth.record()
    booth.door.roster.people = []
    monkeypatch.setattr(booth.door.roster, "refresh", lambda: 1 / 0)
    booth.click("transcribe", booth.last_button("transcribe"))
    assert booth.stt.submitted == [(b"sound", [])] and booth.shown()[1] == ["접수", "접수 안 함"]


def test_bot_without_recorder_does_not_start(tmp_path):
    booth = Booth(tmp_path)
    booth.record()
    run_id = booth.last_button("transcribe")
    booth.door.recorder = None
    booth.click("transcribe", run_id)
    assert booth.stt.submitted == [] and "받아쓰지 않습니다" in booth.slack.calls("chat.postEphemeral")[-1]["text"]


def test_download_to_keeps_only_whole_files(tmp_path, monkeypatch):
    class Answer(io.BytesIO):
        headers = SimpleNamespace(get_content_type=lambda: "audio/mp4")
    sound = b"x" * (3 << 20)
    monkeypatch.setattr(slack_door, "_open", lambda url, token: Answer(sound))
    path = tmp_path / "새 폴더" / "a.part"
    assert slack_door.download_to("u", "t", path, len(sound)) == hashlib.sha256(sound).hexdigest() and path.read_bytes() == sound
    with pytest.raises(OSError, match="다 오지 않음"):
        slack_door.download_to("u", "t", path, len(sound) + 1)


def test_bot_with_keys_takes_recordings(booth, monkeypatch):
    monkeypatch.setattr(config, "STT_PROVIDER", "rtzr")
    monkeypatch.setattr(config, "RTZR_CLIENT_ID", "id")
    monkeypatch.setattr(config, "RTZR_CLIENT_SECRET", "secret")
    recorder, about = open_recorder(booth.store)
    assert recorder.stt.name == "rtzr" and recorder.spawn is in_background and "사용량" in about
    #: 연습과 실제의 녹음 사본은 서로 다른 폴더에 있다.
    assert recorder.folder.parts[-2:] == ("recordings", booth.store.path.stem)
    monkeypatch.setattr(config, "RTZR_CLIENT_ID", "")
    recorder, about = open_recorder(booth.store)
    assert recorder is None and "RTZR_CLIENT_ID" in about


def test_turning_on_connects_the_recorder_and_goes_on(booth, monkeypatch):
    booth.record()
    run_id = booth.last_button("transcribe")
    booth.store.move_recording(run_id, ("waiting",), "sending")
    given = {}
    monkeypatch.setattr("sys.argv", ["slack_door", "--dry"])
    monkeypatch.setattr(slack_door, "SlackDoor", lambda *a, **more: given.update(more) or booth.door)
    for name, fake in {
        "require_env": lambda dry: None, "check_tools": lambda tools: None, "ApprovalService": lambda *a, **more: booth.service,
        "open_recorder": lambda store: (booth.recorder, "녹음도 받습니다"), "listen": lambda door: SimpleNamespace(start=lambda: None),
    }.items():
        monkeypatch.setattr(slack_door, name, fake)
    slack_door.main()
    assert given["recorder"] is booth.recorder and booth.store.recording(run_id)["state"] == "failed"
    assert "맡겨졌는지 알 수 없습니다" in booth.shown()[0]


def test_background_work_does_not_hold_the_caller():
    import threading
    go, done = threading.Event(), threading.Event()
    in_background(lambda: (go.wait(5), done.set()))
    assert not done.is_set()
    go.set()
    assert done.wait(5)
